"""Versioned project ownership and tool choices."""

import hashlib
import json
import re
import sqlite3
import subprocess
from copy import deepcopy
from pathlib import Path

from ergora.configuration import catalog as components
from ergora.configuration.bindings import validate_binding
from ergora.configuration.catalog import DEFAULT_BINDINGS
from ergora.storage.git import offline_git_command
from ergora.storage.state import State, now
from ergora.storage.urls import redact_proxy_url


def _display_proxy(value):
    if value is None:
        return None
    try:
        origin = redact_proxy_url(value)
    except ValueError:
        return "<redacted invalid proxy_url>"
    return origin if "@" in value else value


def project_output(value):
    """Redact stored proxy credentials without rewriting valid configuration receipts."""
    if isinstance(value, list):
        return [project_output(item) for item in value]
    if isinstance(value, dict):
        # Registration previews represent scalar changes with JSON pointers.
        proxy_change = str(value.get("path", "")).endswith("/proxy_url")
        return {key: _display_proxy(item) if key == "proxy_url" or (proxy_change and key in {"before", "after"})
                else project_output(item) for key, item in value.items()}
    return value


def new_document(project_id: str, repo: Path) -> dict:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", project_id):
        raise ValueError("Project ID must use 1–64 letters, digits, underscores or hyphens")
    repo = repo.expanduser().resolve(strict=True)
    command, env = offline_git_command(repo, "rev-parse", "--show-toplevel")
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    except subprocess.TimeoutExpired as error:
        raise ValueError("Timed out determining the project Git root") from error
    if result.returncode:
        raise ValueError("Project root must be an existing Git repository")
    if Path(result.stdout.strip()).resolve() != repo:
        raise ValueError("Choose the Git repository root")
    return {"schema_version": 1, "id": project_id, "repo": str(repo), "created": now(),
            "revision": 1, "bindings": deepcopy(DEFAULT_BINDINGS)}


def create(state: State, project_id: str, repo: Path) -> dict:
    document = new_document(project_id, repo)
    try:
        with state.transaction() as db:
            db.execute("INSERT INTO projects VALUES (?, ?)", (project_id, json.dumps(document)))
    except sqlite3.IntegrityError as error:
        raise ValueError(f"Project already exists: {project_id}") from error
    return document


def list_projects(state: State) -> list[dict]:
    with state.connect() as db:
        return [json.loads(row[0]) for row in db.execute("SELECT document FROM projects ORDER BY id")]


def correction_suggestions_enabled(project: dict) -> bool:
    """Native turns may prepare document proposals only after explicit project opt-in."""
    return project.get("correction_suggestions_enabled") is True


def effective_configuration(project: dict) -> dict:
    """Resolve project bindings without probing tools or modifying stored documents."""
    layers = {}
    for layer in components.LAYERS:
        resolved = components.resolve_binding(project, layer)
        try:
            validate_binding(layer, resolved["binding"])
        except ValueError as error:
            resolved["validation"] = {"valid": False, "error": str(error)}
        else:
            resolved["validation"] = {"valid": True}
        layers[layer] = resolved
    document = {"schema_version": 1, "resolution_version": 1, "scope": "project-bindings",
                "project": {key: project[key] for key in ("id", "repo", "revision")}, "layers": layers,
                "correction_suggestions": {"enabled": correction_suggestions_enabled(project),
                    "source": "project" if "correction_suggestions_enabled" in project else "default"}}
    if "registration" in project:
        document["scope"] = "registered-project"
        registration = project["registration"]
        document["registration"] = {key: deepcopy(registration[key]) for key in ("definition", "sha256", "status")}
    content = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return {**document, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}


def native_authority_revision(project: dict, role: str) -> int:
    revisions = project.get("native_authority_revisions", {})
    if not isinstance(revisions, dict):
        raise ValueError("Invalid recorded native session authority revisions")
    revision = revisions.get(role, project["revision"])
    if type(revision) is not int or not 1 <= revision <= project["revision"]:
        raise ValueError("Invalid recorded native session authority revision")
    return revision


def _configured_native_roles(project: dict) -> dict:
    bindings = project["bindings"]
    return {role: components.resolve_binding(project, role)["binding"]
            for role in components.ROLE_CAPABILITIES if role in bindings or "implementer" in bindings}


def bind(state: State, project_id: str, layer: str, binding: dict, expected_revision: int) -> dict:
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("Expected project revision must be a positive integer")
    validate_binding(layer, binding)
    with state.transaction() as db:
        row = db.execute("SELECT document FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown project: {project_id}")
        document = json.loads(row[0])
        if document["revision"] != expected_revision:
            raise ValueError("Project revision changed; reload before saving")
        if document.get("registration", {}).get("status") == "pending":
            raise ValueError("Project registration is pending; resume it before changing bindings")
        roles = components.ROLE_CAPABILITIES
        before = _configured_native_roles(document)
        revisions = {role: native_authority_revision(document, role) for role in roles}
        document["bindings"][layer] = deepcopy(binding)
        document["revision"] += 1
        after = _configured_native_roles(document)
        document["native_authority_revisions"] = {
            role: document["revision"] if before.get(role) != after.get(role)
            else revisions[role] for role in roles
        }
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(document), project_id))
    return document


def _validate_role_bindings(role_bindings: dict[str, dict]) -> dict[str, dict]:
    if not isinstance(role_bindings, dict) or not role_bindings:
        raise ValueError("Role bindings update requires a non-empty mapping of agent roles")
    validated: dict[str, dict] = {}
    for role, binding in role_bindings.items():
        if role not in components.ROLE_CAPABILITIES:
            raise ValueError(f"Unknown agent role: {role}")
        if not isinstance(binding, dict):
            raise ValueError(f"Role binding for {role} must be a JSON object")
        validate_binding(role, binding)
        validated[role] = deepcopy(binding)
    return validated


def bind_roles(state: State, project_id: str, role_bindings: dict[str, dict], expected_revision: int) -> dict:
    """Atomically validate and update multiple agent role bindings under one revision."""
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("Expected project revision must be a positive integer")
    validated = _validate_role_bindings(role_bindings)
    with state.transaction() as db:
        row = db.execute("SELECT document FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown project: {project_id}")
        document = json.loads(row[0])
        if document["revision"] != expected_revision:
            raise ValueError("Project revision changed; reload before saving")
        if document.get("registration", {}).get("status") == "pending":
            raise ValueError("Project registration is pending; resume it before changing bindings")
        roles = components.ROLE_CAPABILITIES
        before = _configured_native_roles(document)
        changed = [role for role, binding in validated.items() if before.get(role) != binding]
        if not changed:
            return document
        revisions = {role: native_authority_revision(document, role) for role in roles}
        for role, binding in validated.items():
            document["bindings"][role] = binding
        document["revision"] += 1
        after = _configured_native_roles(document)
        document["native_authority_revisions"] = {
            role: document["revision"] if before.get(role) != after.get(role)
            else revisions[role] for role in roles
        }
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(document), project_id))
    return document


def set_correction_suggestions(state: State, project_id: str, enabled: bool, expected_revision: int) -> dict:
    """Change only default project suggestions; original session revisions stay frozen."""
    if type(enabled) is not bool:
        raise ValueError('Correction suggestions require an explicit boolean')
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError('Expected project revision must be a positive integer')
    with state.transaction() as db:
        row = db.execute('SELECT document FROM projects WHERE id=?', (project_id,)).fetchone()
        if row is None:
            raise ValueError(f'Unknown project: {project_id}')
        document = json.loads(row[0])
        if document['revision'] != expected_revision:
            raise ValueError('Project revision changed; reload before saving')
        if document.get('registration', {}).get('status') == 'pending':
            raise ValueError('Project registration is pending; resume it before changing settings')
        if correction_suggestions_enabled(document) != enabled:
            document.pop('native_authority_revisions', None)
        else:
            document['native_authority_revisions'] = {
                role: native_authority_revision(document, role) for role in components.ROLE_CAPABILITIES}
        document['correction_suggestions_enabled'] = enabled
        document['revision'] += 1
        db.execute('UPDATE projects SET document=? WHERE id=?', (json.dumps(document), project_id))
    return document
