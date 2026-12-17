"""Frozen per-leaf Skill selections and exact prompt framing."""

import base64
import json
from dataclasses import asdict, dataclass
from pathlib import Path

from ergora.storage.assets import canonical_json_bytes


@dataclass(frozen=True)
class SkillBindings:
    trees: dict
    leaves: dict
    indexed_leaves: list
    indexed_only: dict

    def write(self, directory: Path) -> None:
        (directory / "bindings.json").write_bytes(canonical_json_bytes(asdict(self)))


def validate_leaf_targets(bindings: dict, agents: set[str]) -> None:
    if unknown := bindings.keys() - agents:
        raise ValueError(f"leaf_skills requires an existing Agent leaf: {', '.join(sorted(unknown))}")


def rendered_bytes(item: dict, *, separator: bool = True) -> int:
    return len(render_resource(item).encode("utf-8")) + (2 if separator else 0)


def uri(name: str, digest: str) -> str:
    return f"definitions/shared-skills/{name}/{digest}"


def catalog_line(name: str, digest: str, description: str) -> str:
    summary = " ".join(description.split())[:160]
    return f"- {name}: {summary} [Task MCP: {uri(name, digest)}/SKILL.md]"


def attachment_text(raw: bytes, name: str) -> str:
    try:
        text = raw.decode("utf-8")
        if "\0" not in text:
            return f"{name}\n{text}"
    except UnicodeDecodeError:
        pass
    return f"{name} (base64)\n" + base64.b64encode(raw).decode("ascii")


def render_resource(item: dict) -> str:
    if item.get("indexed_skill"):
        return item["text"]
    return (f"Resource {','.join(item['ids'])} ({item['kind']}); sources: " +
            json.dumps(item["sources"], sort_keys=True, ensure_ascii=False) + "\n" + item["text"])


def _indexed_only(raw: object, leaves: dict, indexed: list) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Invalid frozen Skill index")
    for path, names in raw.items():
        if path not in indexed or not isinstance(names, list) or not names or not all(
            isinstance(name, str) and name in leaves[path] for name in names
        ):
            raise ValueError("Indexed Skills require a selected Task MCP leaf")
    return raw


def validated_bindings(directory: Path, bindings: object) -> SkillBindings:
    if not isinstance(bindings, dict) or set(bindings) != {"trees", "leaves", "indexed_leaves", "indexed_only"}:
        raise ValueError("Invalid frozen shared Skill bindings")
    trees, leaves, indexed = bindings["trees"], bindings["leaves"], bindings["indexed_leaves"]
    if not isinstance(trees, dict) or not isinstance(leaves, dict) or not isinstance(indexed, list):
        raise ValueError("Invalid frozen shared Skill inventory")
    if not all(isinstance(ids, list) and ids and all(isinstance(skill, str) for skill in ids) for ids in leaves.values()):
        raise ValueError("Invalid shared Skill IDs for a frozen leaf")
    if not all(isinstance(path, str) for path in indexed):
        raise ValueError("Invalid indexed shared Skill leaves")
    if set(trees) != {skill for skills in leaves.values() for skill in skills} or set(indexed) - leaves.keys():
        raise ValueError("Frozen shared Skill trees differ from their selected leaves")
    if {item.name for item in directory.iterdir()} != {"bindings.json", *trees}:
        raise ValueError("Frozen shared Skill inventory has missing or undeclared members")
    return SkillBindings(trees, leaves, indexed, _indexed_only(bindings["indexed_only"], leaves, indexed))
