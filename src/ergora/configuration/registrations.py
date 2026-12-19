"""Unified project registration and recoverable, one-way reference publication."""

import json
import re
import subprocess
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import ergora.configuration.projects as projects
from ergora._paths import DATA_ROOT
from ergora.configuration import catalog as components
from ergora.configuration import registration_files, role_contracts, verification
from ergora.configuration import validation as contracts
from ergora.configuration.bindings import validate_agent_binding, validate_binding
from ergora.configuration.registration_files import validate_installation
from ergora.storage import assets
from ergora.storage.assets import canonical_sha256, is_link, parse_json, read_regular_bytes, write_atomic_bytes
from ergora.storage.git import offline_git_command
from ergora.storage.state import State, file_lock

_SCHEMA = json.loads((DATA_ROOT / "schemas/project-registration.json").read_text(encoding="utf-8"))
MAX_RECOVERY_BYTES = 32 * 1_048_576


def _execution_directories(execution: dict, repo: Path) -> dict:
    normalized = {}
    for key, value in execution.items():
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("Execution directories must be absolute paths")
        path = path.resolve()
        if path.is_relative_to(repo):
            raise ValueError("Execution directories must be outside the business Git repository")
        normalized[key] = str(path)
    return normalized


def _sha(value) -> str:
    return canonical_sha256(value)


def _design_requirements(policy: dict) -> dict:
    """Union frozen requirements without authenticating the configured owner."""
    profile = policy['profile']
    if _sha(profile) != policy['profile_sha256']:
        raise ValueError('Design profile canonical SHA-256 mismatch')
    if _sha({key: value for key, value in policy.items() if key != 'sha256'}) != policy['sha256']:
        raise ValueError('Design policy canonical SHA-256 mismatch')
    result, seen = {}, {}
    for name in ('minimum_questions', 'minimum_knowledge_requirements'):
        items = {}
        for source in (profile, policy):
            for item in source[name]:
                previous = seen.get(item['id'])
                if previous is not None and previous != (name, item):
                    raise ValueError('Conflicting design minimum requirement: ' + item['id'])
                seen[item['id']] = (name, item)
                items[item['id']] = item
        result[name] = list(items.values())
    for name in ('change_kinds', 'required_sections'):
        result[name] = sorted(set(profile[name]) | set(policy[name]))
    limits = profile['limits']
    for name, limit in (('minimum_questions', 'questions'), ('minimum_knowledge_requirements', 'knowledge_requirements')):
        if len(result[name]) > limits[limit]:
            raise ValueError('Design minimum requirements exceed configured capacity: ' + limit)
    if len(result['required_sections']) > 128:
        raise ValueError('Design required sections exceed the packet capacity')
    return deepcopy(result)


def _validate_definition(definition: dict, context: str) -> dict | None:
    contracts.validate(definition, _SCHEMA, context)
    if 'trusted_checks' in definition:
        verification.validate_checks(definition['trusted_checks'])
    if 'design_policy' in definition:
        policy = definition['design_policy']
        requirements = _design_requirements(policy)
        if set(policy['applicable_task_types']) - set(definition['templates']):
            raise ValueError('Design policy task types must be registered project templates')
        return requirements


def _validate_saved(project: dict) -> dict | None:
    registration = project['registration']
    requirements = _validate_definition({**registration['definition'], 'schema_version': registration['schema_version'],
                                         'id': project['id'], 'repo': project['repo']}, 'Saved project registration')
    if registration['sha256'] != _sha({'id': project['id'], 'repo': project['repo'],
                                       'definition': registration['definition']}):
        raise ValueError('Saved registration definition SHA-256 mismatch')
    return requirements


def _revision(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("Expected revision must be a nonnegative integer; use 0 for a new project")


def _current(state: State, project_id: str) -> dict | None:
    with state.connect() as db:
        row = db.execute("SELECT document FROM projects WHERE id=?", (project_id,)).fetchone()
    return json.loads(row[0]) if row else None


def publication_files(project: dict, definition: dict, control_home: str | Path, digest: str) -> dict:
    """Project a registration's four native documents without reading or publishing."""
    marker, scope, policy, config = registration_files.registration_paths(project["id"])
    return {
        marker: {"schema_version": 1, "id": project["id"], "control_home": str(control_home), "definition_sha256": digest},
        scope: definition["scope_policy"],
        policy: {"allowed_task_types": [t for t in definition["templates"] if t != "training-optimization"]},
        config: {"schema_version": 1, "name": project["id"], "repo": project["repo"],
                 **{key: definition[key] for key in ("tracker", "base_sha", "allowed_paths", "checks")},
                 **({'trusted_checks': definition['trusted_checks']} if 'trusted_checks' in definition else {})},
    }


def _recovery_document(root: Path, relative: Path, limit: int) -> dict:
    path = root / relative
    for selected in (path, *path.parents):
        if selected == root:
            break
        if is_link(selected):
            raise ValueError("Registration recovery records cannot use symlinks or reparse points")
    try:
        raw = read_regular_bytes(path, max_bytes=limit)
    except ValueError as error:
        if "byte limit" in str(error):
            raise ValueError(f"Registration recovery record exceeds {limit // 1_048_576} MiB; nothing was truncated") from error
        raise ValueError("Registration recovery requires ordinary files") from error
    value = parse_json(raw.decode('utf-8'), 'registration recovery record', finite=True)
    if not isinstance(value, dict):
        raise ValueError("Registration recovery record must be a JSON object")
    return value


def published_project(control_home: str | Path, project_id: str, operation_id: str, intent_sha256: object) -> dict:
    """Read one original published journal from this home; never consult native current files."""
    if (not isinstance(project_id, str) or re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', project_id) is None
            or not isinstance(operation_id, str) or re.fullmatch('[a-f0-9]{32}', operation_id) is None
            or not isinstance(intent_sha256, str) or re.fullmatch('[a-f0-9]{64}', intent_sha256) is None):
        raise ValueError("Original registration requires the project ID, operation ID and complete intent SHA-256")
    root = Path(control_home)
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Original registration must retain its canonical control directory")
    relative = Path('registrations') / project_id / operation_id
    record = _recovery_document(root, relative.with_suffix('.json'), MAX_RECOVERY_BYTES)
    result = _recovery_document(root, relative.with_suffix('.result.json'), 1_048_576)
    try:
        project = record['after']
        registration = project['registration']
        definition = registration['definition']
        digest = _sha({'id': project_id, 'repo': project['repo'], 'definition': definition})
        if (set(record) != {'schema_version', 'source', 'before', 'after'}
                or type(record['schema_version']) is not int or record['schema_version'] != 1
                or record['source'] != {'kind': 'registration'}
                or type(project['schema_version']) is not int or project['schema_version'] != 1
                or project['id'] != project_id or type(project['revision']) is not int or project['revision'] < 1
                or type(registration['schema_version']) is not int or registration['schema_version'] != 1
                or registration['status'] != 'pending' or registration['operation_id'] != operation_id
                or registration['sha256'] != digest or _sha(record) != intent_sha256
                or _sha(result) != _sha({'schema_version': 1, 'status': 'published', 'operation_id': operation_id,
                                        'intent_sha256': intent_sha256, 'registration_sha256': digest})):
            raise ValueError("Original registration has no matching complete published intent and result")
        _validate_saved(project)
        if Path(project['repo']).resolve() != Path(project['repo']) or not Path(project['repo']).is_absolute():
            raise ValueError("Original repository must retain its registered canonical path")
        for value in definition['execution'].values():
            path = Path(value)
            if not path.is_absolute() or path.resolve() != path or path.is_relative_to(project['repo']):
                raise ValueError("Original execution must retain its registered canonical paths outside the repository")
        expected = publication_files(project, definition, root, digest)
        if registration['files'] != expected:
            raise ValueError("Original registration documents differ from their published definition or control directory")
    except (KeyError, TypeError) as error:
        raise ValueError("Original registration lacks its complete published project") from error
    project = deepcopy(project)
    project['registration']['status'] = 'published'
    return project


def publication_identity(control_home: Path, project: dict) -> dict:
    """Authenticate the current State registration against its original local publication."""
    registration = project.get('registration', {})
    if registration.get('status') != 'published':
        raise ValueError('Project requires a published registration')
    project_id, operation_id = project['id'], registration['operation_id']
    if not isinstance(operation_id, str) or re.fullmatch('[a-f0-9]{32}', operation_id) is None:
        raise ValueError('Project registration has an invalid publication operation ID')
    relative = Path('registrations') / project_id / (operation_id + '.result.json')
    result = _recovery_document(control_home, relative, 1_048_576)
    intent_sha = result.get('intent_sha256')
    original = published_project(control_home, project_id, operation_id, intent_sha)
    if (original['registration'] != registration or original['repo'] != project['repo']
            or original['revision'] > project['revision']):
        raise ValueError('Project does not match its original published registration')
    return {'operation_id': operation_id, 'intent_sha256': intent_sha, 'sha256': registration['sha256']}


def _prepare(state: State, definition: dict, before: dict | None) -> dict:
    if before and 'registration' in before and ('trusted_checks' in definition
            or 'trusted_checks' in before['registration']['definition']):
        raise ValueError('Fixed verification requires a first unified registration; resume the original operation')
    if before and 'registration' in before and ('design_policy' in definition
                                                or 'design_policy' in before['registration']['definition']):
        raise ValueError('Design policy requires a first unified registration; existing registrations cannot be '
                         'upgraded, replaced or downgraded. Resume the original operation; migration is not supported')
    fresh = projects.new_document(definition["id"], Path(definition["repo"]))
    if before is not None:
        if before["repo"] != fresh["repo"]:
            raise ValueError("Control and registered projects must use the same Git repository")
        if before.get("registration", {}).get("status") == "pending":
            raise ValueError("Project registration is pending; resume its existing operation")
    project = deepcopy(before) if before is not None else fresh
    # Historical documents may include layers that no longer exist. Only
    # carry active bindings into this revision, then validate all new inputs.
    project["bindings"] = {layer: value for layer, value in project["bindings"].items() if layer in components.LAYERS}
    project["bindings"].update(deepcopy(definition.get("bindings", {})))
    for layer, binding in project["bindings"].items():
        validate_binding(layer, binding)
    selected = deepcopy(definition)
    for key in ("schema_version", "id", "repo", "bindings"):
        selected.pop(key, None)
    selected["templates"] = sorted(selected["templates"])
    for template in selected["templates"]:
        contract = role_contracts.agent_contract(template)
        for role in contract["agents"]:
            binding = components.resolve_binding(project, role)["binding"]
            validate_agent_binding(role, binding, formal=template != "training-optimization")
        if template != "training-optimization":
            required = set(contract["acceptance"]["required_checks"]) - {"scope", "baseline-regression"}
            missing = required - set(selected["checks"])
            if missing:
                raise ValueError("Missing trusted checks: " + ", ".join(sorted(missing)))
    tracker = selected["tracker"]
    if any(part in (".", "..") for part in tracker["project"].split("/")):
        raise ValueError("Tracker project cannot contain traversal segments")
    if tracker["kind"] == "github" and len(tracker["project"].split("/")) != 2:
        raise ValueError("GitHub tracker requires owner/repository")
    execution = _execution_directories(selected["execution"], Path(project["repo"]))
    selected["execution"] = execution
    validate_installation(Path(execution["installation"]))
    if 'trusted_checks' in selected:
        verification.validate_checks(selected['trusted_checks'], installation=Path(execution['installation']), live=True)
    command, env = offline_git_command(project["repo"], "rev-parse", "--verify",
                                       selected.get("base_sha", "HEAD") + "^{commit}")
    result = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    if result.returncode:
        raise ValueError("Registration requires an existing committed baseline")
    selected["base_sha"] = result.stdout.strip()
    observed = registration_files.registration_io(execution, project["id"], paths=selected["allowed_paths"], scope=selected["scope_policy"])
    if ('design_policy' in selected or 'trusted_checks' in selected) and any(value is not None for value in observed['files'].values()):
        raise ValueError('Design policy or fixed verification requires a first unified registration without existing native projections; '
                         'native registration migration is not supported')
    digest = _sha({"id": project["id"], "repo": project["repo"], "definition": selected})
    files = publication_files(project, selected, state.root, digest)
    if 'trusted_checks' in selected:
        for value in files.values():
            verification.capacity(value, 1_048_576, 'Native registration file')
    project["revision"] = before["revision"] + 1 if before else 1
    project.pop("native_authority_revisions", None)
    project["registration"] = {"schema_version": definition['schema_version'], "definition": selected, "sha256": digest,
                               "status": "pending", "operation_id": uuid.uuid4().hex, "files": files}
    return project


@contextmanager
def _publication_lock(state: State, execution: dict):
    config = Path(execution["config_directory"])
    config.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = config / ".ergora-registration.lock"
    if lock.is_symlink():
        raise ValueError("Registration lock must not be a symlink")
    with file_lock(state.root / ".registrations.lock"), file_lock(lock):
        yield


def _record_bytes(value: dict) -> bytes:
    """Encode recovery files in their on-disk format."""
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def _sync_ancestors(directory: Path, *, stop: Path | None = None) -> None:
    if stop is None:
        return
    resolved_dir = directory.resolve()
    resolved_stop = stop.resolve()
    if resolved_dir == resolved_stop or not resolved_dir.is_relative_to(resolved_stop):
        return
    current = directory.parent
    while True:
        assets.fsync_directory(current)
        if current.resolve() == resolved_stop or current == current.parent:
            break
        current = current.parent


def _record(path: Path, value: dict, *, encoded: bytes | None = None, sync_root: Path | None = None) -> None:
    """Publish a recovery file atomically with directory fsyncs; retries keep its original bytes."""
    if encoded is None:
        encoded = _record_bytes(value)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        write_atomic_bytes(path, encoded, mode=0o600, exclusive=True)
    except FileExistsError as error:
        existing_raw = read_regular_bytes(path, max_bytes=MAX_RECOVERY_BYTES)
        existing = parse_json(existing_raw.decode("utf-8"), "registration recovery record", finite=True)
        if _sha(existing) != _sha(value):
            raise ValueError("Registration recovery record conflicts with the saved operation") from error
        assets.fsync_directory(path.parent)
    _sync_ancestors(path.parent, stop=sync_root)


def _journal(state: State, project: dict) -> Path:
    return state.root / "registrations" / project["id"] / (project["registration"]["operation_id"] + ".json")


def _intent(before: dict | None, project: dict) -> tuple[dict, bytes]:
    record = {"schema_version": 1, "source": {"kind": "registration"}, "before": before, "after": project}
    encoded = _record_bytes(record)
    if len(encoded) > MAX_RECOVERY_BYTES:
        raise ValueError(f'Registration recovery record exceeds {MAX_RECOVERY_BYTES} bytes; nothing was written')
    return record, encoded


def _reserve(state: State, record: dict, encoded: bytes) -> None:
    before, project = record['before'], record['after']
    _record(_journal(state, project), record, encoded=encoded, sync_root=state.root)
    with state.transaction() as db:
        row = db.execute("SELECT document FROM projects WHERE id=?", (project["id"],)).fetchone()
        current = json.loads(row[0]) if row else None
        if current != before:
            raise ValueError("Project revision changed; reload before registering")
        db.execute("INSERT OR REPLACE INTO projects VALUES (?, ?)", (project["id"], json.dumps(project)))


def _finish(state: State, project: dict) -> dict:
    if 'design_policy' in project['registration']['definition'] or 'trusted_checks' in project['registration']['definition']:
        _validate_saved(project)
    registration = project["registration"]
    journal = _journal(state, project)
    record = _recovery_document(state.root, journal.relative_to(state.root), MAX_RECOVERY_BYTES)
    if (record.get("source") != {"kind": "registration"}
            or record["after"]["registration"] != {**registration, "status": "pending"}
            or record["after"]["id"] != project["id"] or record["after"]["repo"] != project["repo"]):
        raise ValueError("Project does not match its saved recovery intent")
    execution = registration["definition"]["execution"]
    validate_installation(Path(execution["installation"]))
    if 'trusted_checks' in registration['definition']:
        verification.validate_checks(registration['definition']['trusted_checks'],
            installation=Path(execution['installation']), live=True)
    registration_files.registration_io(execution, project["id"], files=registration["files"], publish=True)
    with state.transaction() as db:
        current = json.loads(db.execute("SELECT document FROM projects WHERE id=?", (project["id"],)).fetchone()[0])
        if current != project:
            raise ValueError("Project revision changed during publication; reload and resume")
        project = deepcopy(project)
        project["registration"]["status"] = "published"
        db.execute("UPDATE projects SET document=? WHERE id=?", (json.dumps(project), project["id"]))
    result = {"schema_version": 1, "status": "published", "operation_id": registration["operation_id"],
              "intent_sha256": _sha(record), "registration_sha256": registration["sha256"]}
    _record(journal.with_suffix(".result.json"), result, sync_root=state.root)
    return project


def register(state: State, definition: dict, expected_revision: int) -> dict:
    _revision(expected_revision)
    _validate_definition(definition, "Project registration")
    before = _current(state, definition["id"])
    if (before["revision"] if before else 0) != expected_revision:
        raise ValueError("Project revision changed; reload before registering")
    project = _prepare(state, definition, before)
    registration = project["registration"]
    record, encoded = _intent(before, project)
    with _publication_lock(state, registration["definition"]["execution"]):
        if _current(state, project["id"]) != before:
            raise ValueError("Project revision changed; reload before registering")
        if 'design_policy' in registration['definition'] or 'trusted_checks' in registration['definition']:
            existing = registration_files.registration_io(registration['definition']['execution'], project['id'])
            if any(value is not None for value in existing['files'].values()):
                raise ValueError('Design policy or fixed verification requires a first unified registration without existing native projections')
        observed = registration_files.registration_io(registration["definition"]["execution"], project["id"], files=registration["files"])
        marker = registration_files.registration_paths(project["id"])[0]
        if observed["files"][marker] is None and any(value is not None for value in observed["files"].values()):
            raise ValueError("Existing files have no registration ownership marker. Select a clean execution config directory.")
        _reserve(state, record, encoded)
        return _finish(state, project)


def resume(state: State, project_id: str, expected_revision: int) -> dict:
    _revision(expected_revision)
    project = state.project(project_id)
    if project["revision"] != expected_revision:
        raise ValueError("Project revision changed; reload before resuming")
    if "registration" not in project:
        raise ValueError("Project has no saved registration to resume")
    with _publication_lock(state, project["registration"]["definition"]["execution"]):
        if state.project(project_id) != project:
            raise ValueError("Project revision changed; reload before resuming")
        return _finish(state, project)


def status(state: State, project_id: str) -> dict:
    project = state.project(project_id)
    if "registration" not in project:
        return {"project": project_id, "revision": project["revision"], "status": "unregistered"}
    registration = project["registration"]
    effective_requirements = None
    if 'design_policy' in registration['definition'] or 'trusted_checks' in registration['definition']:
        effective_requirements = _validate_saved(project)
    observed = registration_files.registration_io(registration["definition"]["execution"], project_id)
    files = {path: "missing" if observed["files"][path] is None else
             "matches" if _sha(observed["files"][path]["document"]) == _sha(value) else "differs"
             for path, value in registration["files"].items()}
    tracker = registration["definition"]["tracker"]
    duplicate_tracker = any(other["tracker"] == tracker for other in observed["other_projects"])
    result = {"project": project_id, "revision": project["revision"], "status": registration["status"],
            "registration_schema_version": registration['schema_version'],
            "sha256": registration["sha256"], "files": files, "duplicate_tracker": duplicate_tracker,
            "consistent": all(value == "matches" for value in files.values()) and not duplicate_tracker,
            "recovery_record": str(_journal(state, project))}
    fixed_snapshot = verification.snapshot(project)
    if fixed_snapshot is not None:
        result['verification'] = {'scope': 'operator-fixed CPU text observations; stdlib only',
            'required_checks': sorted(registration['definition']['trusted_checks']),
            'snapshot_sha256': fixed_snapshot['sha256'], 'execution_observed': False,
            'protected_human_assurance': False}
    if 'design_policy' in registration['definition']:
        policy = registration['definition']['design_policy']
        result['design'] = {'policy': deepcopy(policy), 'sha256': policy['sha256'],
            'profile_sha256': policy['profile_sha256'], 'effective_requirements': effective_requirements,
            'execution_supported': False, 'actor_assurance': {'required': policy['profile']['required_actor_assurance'],
                'available': False, 'code': 'human_channel_unavailable'}}
    return result
