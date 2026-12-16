"""Agent Skills assets, content identities and atomic version-head history."""

import difflib
import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, TypedDict, Unpack

from ergora.configuration.document_yaml import load_document_yaml
from ergora.storage.assets import digest_tree, is_link, relative_path
from ergora.storage.state import State, file_lock, now


def _valid_name(name: object) -> bool:
    return isinstance(name, str) and len(name) <= 64 and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is not None


def _check_project_name(name: str) -> None:
    if name.startswith("ergora-"):
        raise ValueError("The ergora- prefix is reserved for bundled Skills")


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
    result: dict = {"name": name, "description": description}
    if "optional_references" in frontmatter:
        optional_refs = _valid_optional_references(frontmatter["optional_references"])
        if optional_refs:
            result["optional_references"] = optional_refs
    return result


def versions(state: State, project_id: str, *, heads_only: bool = False) -> dict:
    state.project(project_id)
    with state.connect() as db:
        active = [dict(row) for row in db.execute("SELECT * FROM skill_heads WHERE project=?", (project_id,))]
        if heads_only:
            return {"active": active}
        return {"versions": [json.loads(row[0]) for row in db.execute(
                    "SELECT document FROM skill_versions WHERE project=? ORDER BY rowid DESC", (project_id,))],
                "active": active,
                "history": [json.loads(row[0]) for row in db.execute(
                    "SELECT document FROM skill_events WHERE project=? ORDER BY rowid DESC", (project_id,))]}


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


class HeadDecision(NamedTuple):
    expected_revision: int
    reason: str


def rollback(state: State, project_id: str, name: str, digest: str,
             *decision: *tuple[int, str], **fields) -> dict:
    """Restore a previously active version after an explicit operator decision."""
    approval = HeadDecision(*decision, **fields)
    target = get(state, project_id, digest)
    if target["name"] != name:
        raise ValueError("Rollback target is a different skill")
    history = versions(state, project_id)["history"]
    if not any(event["to"] == digest for event in history):
        raise ValueError("Rollback target was never an active version")
    return move_head(state, project_id, name, digest, approval.expected_revision, "rollback", approval.reason)


class _AdoptionEvidence(TypedDict, total=False):
    expected_digest: str | None
    evidence: list[str] | None


@dataclass(frozen=True)
class _HeadChange:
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
              *decision: *tuple[int, str, str], **proof: Unpack[_AdoptionEvidence]) -> dict:
    """Record the expected revision, action and reason with any evaluated baseline evidence."""
    change = _HeadChange(*decision, **proof)
    if not change.reason.strip():
        raise ValueError("A reason is required for adoption or rollback")
    with state.transaction() as db:
        head = db.execute("SELECT digest,revision FROM skill_heads WHERE project=? AND name=?", (project_id, name)).fetchone()
        event = change.event(head, digest)
        db.execute("UPDATE skill_heads SET digest=?,revision=? WHERE project=? AND name=?",
                   (digest, event["revision"], project_id, name))
        db.execute("INSERT INTO skill_events VALUES (?, ?, ?)", (project_id, name, json.dumps(event)))
    return event
