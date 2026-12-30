"""Agent Skills assets, content identities and atomic version-head history."""

import difflib
import json
import math
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ergora.configuration.document_yaml import load_document_yaml
from ergora.storage.assets import digest_tree, is_link, relative_path
from ergora.storage.state import State, file_lock, now


def _valid_name(name: object) -> bool:
    return isinstance(name, str) and len(name) <= 64 and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is not None


def _check_project_name(name: str) -> None:
    if name.startswith("ergora-"):
        raise ValueError("The ergora- prefix is reserved for bundled Skills")


def project_selector(name: str, digest: str) -> str:
    return f"project:{name}@{digest}"


def parse_leaf_selector(selector: object) -> tuple[str, str | None]:
    """Return the loading name and, for a project Skill, its required tree digest."""
    if isinstance(selector, str):
        if _valid_name(selector):
            return selector, None
        if selector.startswith("project:"):
            name, _, digest = selector.removeprefix("project:").partition("@")
            if _valid_name(name) and re.fullmatch(r"[0-9a-f]{64}", digest):
                _check_project_name(name)
                return name, digest
    raise ValueError("Invalid Skill selector. Use a bundled Skill ID or project:<name>@<64 lowercase hex digits>")


def _valid_optional_references(raw: object) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("Skill optional_references must be a list of relative paths under references/")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        rel = relative_path(item, "Skill optional reference")
        if len(rel.parts) < 2 or rel.parts[0] != "references":
            raise ValueError(f"Invalid Skill optional reference path: {item!r}")
        if item in seen:
            raise ValueError(f"Duplicate Skill optional reference path: {item!r}")
        seen.add(item)
        cleaned.append(item)
    return cleaned


def check_optional_references(files: dict[str, object] | set[str], meta: dict) -> None:
    """Verify every declared optional reference exists inside the frozen Skill tree."""
    for rel in meta.get("optional_references", ()):
        if rel not in files:
            raise ValueError(f"Skill {meta['name']} missing declared optional reference: {rel}")


def validate_skill_metadata(files: dict[str, object] | set[str], skill_text: str, expected_name: str,
                            error_message: str) -> dict:
    """Parse SKILL.md, enforce name parity, and verify declared optional references exist."""
    meta = parse_metadata(skill_text)
    if meta["name"] != expected_name or "\0" in skill_text:
        raise ValueError(error_message)
    check_optional_references(files, meta)
    return meta


def _missing_or_linked_file(directory: Path, rel: str) -> bool:
    parts = Path(rel).parts
    try:
        if any(is_link(directory / Path(*parts[:i])) for i in range(1, len(parts) + 1)):
            return True
    except OSError:
        return True
    return not (directory / rel).is_file()


def metadata(directory: Path) -> dict:
    if is_link(directory) or not directory.is_dir():
        raise ValueError(f"Skill directory must be an ordinary directory: {directory.name}")
    if _missing_or_linked_file(directory, "SKILL.md"):
        raise ValueError(f"Skill missing ordinary SKILL.md: {directory.name}")
    meta = parse_metadata((directory / "SKILL.md").read_text(encoding="utf-8-sig"))
    for rel in meta.get("optional_references", ()):
        if _missing_or_linked_file(directory, rel):
            raise ValueError(f"Skill {meta['name']} missing declared optional reference: {rel}")
    return meta


def _activation(frontmatter: dict) -> dict:
    activation = frontmatter.get("activation", "index")
    if activation not in ("index", "eager", "manual"):
        raise ValueError("Skill activation must be index, eager or manual")
    scope = frontmatter.get("applies_to", {})
    if not isinstance(scope, dict) or scope.keys() - {"workflows", "roles", "leaves"}:
        raise ValueError("Skill applies_to must be a mapping with only workflows, roles or leaves")
    normalized = {}
    for key, items in scope.items():
        if not isinstance(items, list) or not items or not all(isinstance(i, str) and i.strip() for i in items):
            raise ValueError(f"Skill applies_to.{key} requires a non-empty list of non-empty strings")
        normalized[key] = list(dict.fromkeys(i.strip() for i in items))
    if activation == "eager" and not normalized:
        raise ValueError("Skill activation eager requires a non-empty applies_to mapping")
    return {"activation": activation, **({"applies_to": normalized} if normalized else {})}


_MAX_METADATA_DEPTH = 4
_MAX_METADATA_ENTRIES = 64
_MAX_METADATA_KEY_LEN = 128
_MAX_METADATA_STR_LEN = 1024
_MAX_METADATA_BYTES = 4096
_MIN_METADATA_INT = -(2**63)
_MAX_METADATA_INT = 2**63 - 1


def _valid_metadata_value(value: object, *, depth: int, counter: list[int]) -> object:
    counter[0] += 1
    if counter[0] > _MAX_METADATA_ENTRIES:
        raise ValueError("Skill metadata exceeds maximum entry count")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if not _MIN_METADATA_INT <= value <= _MAX_METADATA_INT:
            raise ValueError("Skill metadata integers must fit within signed 64-bit bounds")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Skill metadata floats must be finite")
        return value
    if isinstance(value, str):
        if "\0" in value or len(value) > _MAX_METADATA_STR_LEN:
            raise ValueError("Skill metadata strings must be <= 1024 characters without NUL bytes")
        return value
    if depth >= _MAX_METADATA_DEPTH:
        raise ValueError("Skill metadata exceeds maximum nesting depth")
    if isinstance(value, list):
        return [_valid_metadata_value(item, depth=depth + 1, counter=counter) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str) or not 1 <= len(k) <= _MAX_METADATA_KEY_LEN or "\0" in k:
                raise ValueError("Skill metadata keys must be non-empty strings (<= 128 chars) without NUL bytes")
            cleaned[k] = _valid_metadata_value(v, depth=depth + 1, counter=counter)
        return cleaned
    raise ValueError("Skill metadata values must be JSON-compatible primitives, lists or mappings")


def _valid_metadata(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError("Skill metadata must be a mapping")
    cleaned = _valid_metadata_value(raw, depth=0, counter=[0])
    if not isinstance(cleaned, dict):
        raise ValueError("Skill metadata must be a mapping")
    if len(json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")) > _MAX_METADATA_BYTES:
        raise ValueError(f"Skill metadata exceeds {_MAX_METADATA_BYTES} serialized bytes")
    return cleaned


def parse_metadata(text: str) -> dict:
    """Read the same Agent Skills metadata before or after directory publication."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError("SKILL.md requires YAML frontmatter")
    frontmatter = load_document_yaml(text[4:].split("\n---\n", 1)[0], "skill YAML frontmatter")
    if not isinstance(frontmatter, dict):
        raise ValueError("Skill frontmatter must be a mapping")
    name = frontmatter.get("name")
    description = frontmatter.get("description")
    if not _valid_name(name) or not isinstance(description, str) or not 1 <= len(description) <= 1024:
        raise ValueError("Agent Skills requires a lowercase kebab name (1–64) and description (1–1024)")
    supported = {"name", "description", "license", "compatibility", "metadata", "allowed-tools",
                 "optional_references", "activation", "applies_to"}
    if unknown := frontmatter.keys() - supported:
        raise ValueError(f"Unknown Skill frontmatter keys: {sorted(unknown)}")
    result: dict = {"name": name, "description": description, **_activation(frontmatter)}
    if "optional_references" in frontmatter:
        optional_refs = _valid_optional_references(frontmatter["optional_references"])
        if optional_refs:
            result["optional_references"] = optional_refs
    if "metadata" in frontmatter and frontmatter["metadata"] is not None:
        meta = _valid_metadata(frontmatter["metadata"])
        if meta:
            result["metadata"] = meta
    return result


def versions(state: State, project_id: str, *, heads_only: bool = False) -> dict:
    state.project(project_id)
    with state.connect() as db:
        rows = db.execute("""
            SELECT h.*, v.document, (SELECT document FROM skill_events
                WHERE project=h.project AND name=h.name ORDER BY rowid DESC LIMIT 1) AS latest
            FROM skill_heads h JOIN skill_versions v ON v.project=h.project AND v.digest=h.digest
            WHERE h.project=? ORDER BY h.name
        """, (project_id,))
        active = []
        for row in rows:
            head = dict(row)
            version = json.loads(head.pop("document"))
            head.update(active=json.loads(head.pop("latest") or "{}").get("action") != "deactivate",
                        activation=version.get("activation", "index"), description=version["description"], applies_to=version.get("applies_to", {}))
            active.append(head)
        if heads_only:
            return {"active": active}
        return {"versions": [json.loads(row[0]) for row in db.execute(
                    "SELECT document FROM skill_versions WHERE project=? ORDER BY rowid DESC", (project_id,))],
                "active": active,
                "history": [json.loads(row[0]) for row in db.execute(
                    "SELECT document FROM skill_events WHERE project=? ORDER BY rowid DESC", (project_id,))]}


def _set_active(state: State, project_id: str, name: str, event: dict, expected_revision: int | None) -> dict:
    state.project(project_id)
    if event["reason"] is None:
        event["reason"] = f"Operator {event['action']}d project skill"
    if not event["reason"].strip():
        raise ValueError("A reason is required to change Skill activation")
    with state.transaction() as db:
        head = db.execute("SELECT digest,revision FROM skill_heads WHERE project=? AND name=?", (project_id, name)).fetchone()
        if head is None:
            raise ValueError(f"Unknown project Skill: {name}")
        if expected_revision is not None and head["revision"] != expected_revision:
            raise ValueError("Active skill changed; reload the current revision")
        revision = head["revision"] + 1
        event.update({"from": head["digest"], "to": head["digest"], "revision": revision, "at": now()})
        db.execute("UPDATE skill_heads SET revision=? WHERE project=? AND name=?", (revision, project_id, name))
        db.execute("INSERT INTO skill_events VALUES (?, ?, ?)", (project_id, name, json.dumps(event)))
    return event


def deactivate(state: State, project_id: str, name: str, reason: str | None = None,
               *, expected_revision: int | None = None) -> dict:
    return _set_active(state, project_id, name, {"action": "deactivate", "reason": reason}, expected_revision)


def activate(state: State, project_id: str, name: str, reason: str | None = None,
             *, expected_revision: int | None = None) -> dict:
    return _set_active(state, project_id, name, {"action": "activate", "reason": reason}, expected_revision)


def import_hint(version: dict) -> str:
    name, project = version["name"], version["project"]
    if version.get("activation") == "manual":
        return f"Manual only. Use --leaf-skill PATH={project_selector(name, version['digest'])}"
    scope = "Matching leaves" if version.get("applies_to") else "General non-review workflows"
    return (f"{scope} when active. To opt out, run ergora project skill deactivate {project} {name} "
            "or use --no-project-skills for one run")


def get(state: State, project_id: str, digest: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        row = db.execute("SELECT document FROM skill_versions WHERE project=? AND digest=?", (project_id, digest)).fetchone()
    if row is None:
        raise ValueError("Unknown skill version in this project")
    document = json.loads(row[0])
    actual, _ = digest_tree(Path(document["path"]))
    if actual != digest:
        raise ValueError("Stored skill content changed; refuse to use modified evidence")
    return document


def diff(state: State, project_id: str, baseline: str, candidate: str) -> dict:
    before, after = get(state, project_id, baseline), get(state, project_id, candidate)
    before_text = (Path(before["path"]) / "SKILL.md").read_text(encoding="utf-8")
    after_text = (Path(after["path"]) / "SKILL.md").read_text(encoding="utf-8")
    changed = [name for name in sorted(set(before["files"]) | set(after["files"])) if before["files"].get(name) != after["files"].get(name)]
    return {"diff": "".join(difflib.unified_diff(before_text.splitlines(True), after_text.splitlines(True), fromfile=baseline[:12], tofile=candidate[:12])),
            "changed_files": changed, "baseline": before, "candidate": after}


def import_bundle(state: State, project_id: str, source: Path, hypothesis: str = "Imported candidate",
                  parent: str | None = None) -> dict:
    state.project(project_id)
    source = source.expanduser().resolve(strict=True)
    original_digest, _ = digest_tree(source)
    publication = state.root / "skills" / project_id / original_digest
    publication.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=publication) as temporary:
        copy = Path(temporary) / "bundle"
        shutil.copytree(source, copy, symlinks=True)
        digest, files = digest_tree(copy)
        if digest != original_digest:
            raise ValueError("Skill source changed while importing; retry a stable source")
        meta = metadata(copy)
        _check_project_name(meta["name"])
        if source.name != meta["name"]:
            raise ValueError("Source directory name must match the skill name")
        if parent is not None and get(state, project_id, parent)["name"] != meta["name"]:
            raise ValueError("Candidate parent belongs to a different skill")
        destination = publication / meta["name"]
        with file_lock(publication / ".import.lock"):
            with state.connect() as db:
                existing = db.execute("SELECT document FROM skill_versions WHERE project=? AND digest=?", (project_id, digest)).fetchone()
            actual = digest_tree(destination)[0] if destination.exists() else None
            if actual != digest:
                if existing:
                    raise ValueError("Stored skill content changed; refuse to replace registered evidence")
                # Only an unregistered orphan can be replaced. The verified copy
                # shares its parent filesystem so readers never see a partial tree.
                if destination.exists():
                    shutil.rmtree(destination)
                copy.rename(destination)
            if existing:
                return json.loads(existing[0])
            with state.transaction() as db:
                previous = db.execute("SELECT digest FROM skill_heads WHERE project=? AND name=?", (project_id, meta["name"])).fetchone()
                document = {**meta, "project": project_id, "digest": digest, "path": str(destination), "files": files,
                            "parent": parent or (previous[0] if previous else None), "hypothesis": hypothesis,
                            "source": str(source), "created": now()}
                db.execute("INSERT INTO skill_versions VALUES (?, ?, ?)", (project_id, digest, json.dumps(document)))
                if previous is None:
                    db.execute("INSERT INTO skill_heads VALUES (?, ?, ?, 1)", (project_id, meta["name"], digest))
                    event = {"action": "baseline", "to": digest, "reason": "Initial imported baseline; not a measured improvement", "at": now()}
                    db.execute("INSERT INTO skill_events VALUES (?, ?, ?)", (project_id, meta["name"], json.dumps(event)))
    return document


def export(state: State, project_id: str, digest: str, destination: Path) -> dict:
    document = get(state, project_id, digest)
    if destination.exists():
        raise ValueError("Choose a new export directory")
    if destination.name != document["name"]:
        raise ValueError("Export directory name must match the skill name")
    shutil.copytree(document["path"], destination)
    return {"digest": digest, "destination": str(destination.resolve())}


@dataclass(frozen=True)
class HeadDecision:
    expected_revision: int
    reason: str


def rollback(state: State, project_id: str, name: str, digest: str,
             approval: HeadDecision) -> dict:
    """Restore a previously active version after an explicit operator decision."""
    target = get(state, project_id, digest)
    if target["name"] != name:
        raise ValueError("Rollback target is a different skill")
    history = versions(state, project_id)["history"]
    if not any(event["to"] == digest for event in history):
        raise ValueError("Rollback target was never an active version")
    return move_head(state, project_id, name, digest, HeadChange(approval.expected_revision, "rollback", approval.reason))


@dataclass(frozen=True)
class HeadChange:
    expected_revision: int
    action: str
    reason: str
    expected_digest: str | None = None
    evidence: list[str] | None = None

    def event(self, head, digest: str) -> dict:
        if (head is None or head["revision"] != self.expected_revision
                or (self.expected_digest and head["digest"] != self.expected_digest)):
            raise ValueError("Active skill changed; reload and evaluate the current baseline")
        return {"action": self.action, "from": head["digest"], "to": digest,
                "revision": self.expected_revision + 1, "evidence": self.evidence or [],
                "reason": self.reason, "at": now()}


def move_head(state: State, project_id: str, name: str, digest: str,
              change: HeadChange) -> dict:
    """Record the expected revision, action and reason with any evaluated baseline evidence."""
    if not change.reason.strip():
        raise ValueError("A reason is required for adoption or rollback")
    with state.transaction() as db:
        head = db.execute("SELECT digest,revision FROM skill_heads WHERE project=? AND name=?", (project_id, name)).fetchone()
        event = change.event(head, digest)
        db.execute("UPDATE skill_heads SET digest=?,revision=? WHERE project=? AND name=?",
                   (digest, event["revision"], project_id, name))
        db.execute("INSERT INTO skill_events VALUES (?, ?, ?)", (project_id, name, json.dumps(event)))
    return event
