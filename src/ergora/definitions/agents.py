"""Static specialist recipes: verified bundles and an immutable-version library."""

from pathlib import Path
from typing import Any, TypedDict, Unpack

import ergora.definitions.bundles as definition_bundles
from ergora.configuration import bindings
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.storage.state import State

MAX_RESULT_BYTES = 8_388_608
SUMMARY_FIELDS = ("summary", "response", "message", "conclusion", "report")


def response_text(document: dict[str, Any]) -> str | None:
    artifacts = document.get("artifacts")
    response = artifacts.get("response") if isinstance(artifacts, dict) else None
    return response if isinstance(response, str) and response.strip() not in ("", "null") else None


def result_schema(names: list[str], review: bool = False) -> dict:
    properties = {"summary": {"type": "string", "pattern": r"\S"}, "artifacts": {"type": "object", "properties":
                  {name: {"type": "string", "pattern": r"\S"} for name in names}, "required": names, "additionalProperties": False}}
    if review:
        properties["decision"] = {"type": "string", "enum": ["approve", "request-changes"]}
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def validate_result(result: dict, schema: dict, *, allow_omitted_response: bool = False) -> dict:
    candidate = result
    if allow_omitted_response:
        artifacts = result.get("artifacts") if isinstance(result, dict) else None
        if isinstance(artifacts, dict) and "response" not in artifacts:
            # Validate missing evidence through the declared nullable field, preserving the original result.
            candidate = {**result, "artifacts": {**artifacts, "response": None}}
    contracts.validate(candidate, schema, "Agent result")
    return result


def _inspect_bundle(source: Path, *, material: bool = False) -> dict:
    return definition_bundles.inspect_bundle(source, "agent.json", {1: contracts.AGENT_DEFINITION}, "Agent", material=material)


def validate_admission(document: dict) -> None:
    """Apply today's role/backend contract to an already integrity-checked package."""
    definition = document["definition"]
    components.validate_agent_minimum(definition["backend"], definition.get("invocation_minimum"))
    for role in definition["roles"]:
        if role not in components.ROLE_CAPABILITIES:
            raise ValueError(f"Unknown agent role: {role}")
        bindings.validate_agent_binding(role, definition["backend"])


def inspect_bundle(source: Path, *, material: bool = False) -> dict:
    """Verify content and current admission, without invoking a backend or script."""
    document = _inspect_bundle(source, material=material)
    validate_admission(document)
    return document


def library(root: Path) -> definition_bundles.DefinitionLibrary:
    return definition_bundles.DefinitionLibrary(root, "agent", contracts.AGENT_DEFINITION, _inspect_bundle,
                                              import_inspector=inspect_bundle)


def import_bundle(state: State, source: Path) -> dict:
    return library(state.root).import_bundle(source)


class _RevisionOptions(TypedDict, total=False):
    publish: bool
    resource_changes: dict | None
    accepted_candidate: dict | None
    preview_resources: bool


class _FileWindow(TypedDict, total=False):
    offset: int
    limit: int


def revise(state: State, identity: str, version: str, base_digest: str, definition: dict,
           **options: Unpack[_RevisionOptions]) -> dict:
    allowed = _RevisionOptions.__required_keys__ | _RevisionOptions.__optional_keys__
    if not _RevisionOptions.__required_keys__ <= options.keys() <= allowed:
        raise TypeError("Unsupported agent revision options")
    return library(state.root).revise(identity, version, base_digest, definition, **options)


def read_file(state: State, identity: str, version: str, base_digest: str, path: str,
              **window: Unpack[_FileWindow]) -> dict:
    return library(state.root).read_file(identity, version, base_digest, path, **window)


def get(state: State, identity: str, version: str, *, material: bool = False) -> dict:
    return library(state.root).get(identity, version, material=material)


def definitions(state: State, *, role: str | None = None, specialty: str | None = None) -> list[dict]:
    return [{**item["definition"], "digest": item["digest"]} for item in library(state.root).documents()
            if (role is None or role in item["definition"]["roles"]) and
            (specialty is None or specialty in item["definition"]["specialties"])]


def export(state: State, identity: str, version: str, destination: Path) -> dict:
    return library(state.root).export(identity, version, destination)


def verify_store(root: Path) -> int:
    """Check every registered reference without constructing/migrating State."""
    return library(root).verify()
