"""Registration-owned fixed CPU verification check declarations and snapshots."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

from ergora.storage.assets import manifest_digest, observation_bytes
from ergora.storage.assets import relative_input_path as relative

SOURCE_BYTES = 128 * 1024
CANDIDATE_BYTES = 256 * 1024
OBSERVATION_BYTES = 64 * 1024
ARTIFACT_BYTES = 1_000_000
# JSON can escape every byte of an observation; reserve the complete raw text
# plus comparison values before admitting a process, then check actual encoding.
RESULT_RESERVE = 14 * OBSERVATION_BYTES
INTEGER_LIMIT = 2**53 - 1


def sha(value) -> str:
    return hashlib.sha256(observation_bytes(value, 16 * 1_048_576)).hexdigest()


def capacity(value, limit: int, label: str, *, reserve: int = 0, compact: bool = False) -> None:
    raw = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(',', ':') if compact else None,
        indent=None if compact else 2,
    ).encode('utf-8')
    if len(raw) + reserve > limit:
        raise ValueError(label + ' exceeds its complete encoded capacity; nothing was truncated')


def require_fields(value, names, label) -> None:
    if not isinstance(value, dict) or set(value) != set(names):
        raise ValueError(label + ' has missing or unsupported fields')


def require_digest(value) -> None:
    if not isinstance(value, str) or re.fullmatch('[a-f0-9]{64}', value) is None:
        raise ValueError('Fixed verification requires complete SHA-256 identities')


def require_check_id(value) -> None:
    if not isinstance(value, str) or re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value) is None:
        raise ValueError('Fixed verification requires stable check and case IDs')


def value_bytes(value) -> bytes:
    """One exact JSON domain: bool is distinct from int, and floats are absent."""
    raw = observation_bytes(value, SOURCE_BYTES)
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif type(item) is int:
            if not -INTEGER_LIMIT <= item <= INTEGER_LIMIT:
                raise ValueError('Fixed verification integers exceed the exact JSON domain')
        elif item is not None and type(item) not in (str, bool):
            raise ValueError('Fixed verification values do not support floats or non-JSON types')
    return raw


def runtime_identity(executable: Path) -> dict:
    executable = Path(executable)
    if not executable.is_absolute() or str(executable) != os.path.normpath(str(executable)):
        raise ValueError('Fixed verification runtime must be the selected absolute installation Python')
    target = executable.resolve(strict=True)
    with target.open('rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Fixed verification runtime must resolve to an ordinary executable')
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    if not os.access(target, os.X_OK):
        raise ValueError('Fixed verification runtime is not executable')
    return {'executable': str(executable), 'resolved': str(target), 'sha256': digest}


def _validate_source(source: dict, entrypoint: str) -> int:
    total = 0
    require_fields(source, ('files', 'digest'), 'Fixed source')
    if not isinstance(source['files'], dict) or not 1 <= len(source['files']) <= 64:
        raise ValueError('Fixed verification source requires 1–64 ordinary files')
    inventory = {}
    for name, item in source['files'].items():
        relative(name)
        if '.git' in PurePosixPath(name).parts or any(parent.as_posix() in source['files'] for parent in PurePosixPath(name).parents):
            raise ValueError('Fixed source paths conflict or contain .git')
        require_fields(item, ('text', 'sha256', 'executable_bits'), 'Fixed source file')
        if not isinstance(item['text'], str):
            raise ValueError('Fixed source must retain complete UTF-8 text')
        raw = item['text'].encode('utf-8')
        total += len(raw)
        if (hashlib.sha256(raw).hexdigest() != item['sha256'] or type(item['executable_bits']) is not int
                or item['executable_bits'] & ~0o111):
            raise ValueError('Fixed source bytes or executable bits differ from their identity')
        inventory[name] = {key: item[key] for key in ('sha256', 'executable_bits')}
    if source['digest'] != manifest_digest(inventory):
        raise ValueError('Fixed source inventory digest mismatch')
    if relative(entrypoint) not in source['files'] or not entrypoint.endswith('.py'):
        raise ValueError('Fixed verification requires one frozen Python entrypoint')
    return total


def _validate_runtime(runtime: dict, installation: Path | None, live: bool) -> None:
    require_fields(runtime, ('executable', 'resolved', 'sha256'), 'Fixed runtime')
    require_digest(runtime['sha256'])
    for key in ('executable', 'resolved'):
        value = runtime[key]
        if not isinstance(value, str) or '\0' in value:
            raise ValueError('Fixed runtime paths must be canonical absolute paths')
        posix, windows = PurePosixPath(value), PureWindowsPath(value)
        if not ((posix.is_absolute() and str(posix) == value and '..' not in posix.parts)
                or (windows.is_absolute() and str(windows) == value and '..' not in windows.parts)):
            raise ValueError('Fixed runtime paths must be canonical absolute paths')
    if installation is not None and runtime['executable'] != str(installation / '.venv/bin/python'):
        raise ValueError('Fixed runtime differs from the selected installation Python')
    if live and runtime_identity(Path(runtime['executable'])) != runtime:
        raise ValueError('Fixed verification runtime identity changed')


def _validate_cases(cases: list) -> int:
    total = 0
    if not isinstance(cases, list) or not cases:
        raise ValueError('Fixed verification requires named cases')
    ids = set()
    for case in cases:
        require_fields(case, ('id', 'input', 'expected'), 'Fixed case')
        require_check_id(case['id'])
        if case['id'] in ids:
            raise ValueError('Duplicate fixed verification case')
        ids.add(case['id'])
        total += len(value_bytes(case['input'])) + len(value_bytes(case['expected']))
    return total


def validate_checks(checks: dict, *, installation: Path | None = None, live: bool = False) -> dict:
    if not isinstance(checks, dict) or not 1 <= len(checks) <= 4:
        raise ValueError('Fixed verification requires 1–4 mandatory checks')
    total, cases_count = 0, 0
    for ident, check in checks.items():
        require_check_id(ident)
        require_fields(check, ('format', 'coverage', 'entrypoint', 'source', 'runtime', 'candidate_paths', 'cases', 'wall_seconds'), 'Fixed check')
        if check['format'] != 'fixed-text-observations':
            raise ValueError('Unsupported fixed verification format')
        if not isinstance(check['coverage'], str) or not check['coverage'].strip() or len(check['coverage']) > 4096:
            raise ValueError('Fixed verification requires an explicit bounded coverage obligation')
        if type(check['wall_seconds']) is not int or not 1 <= check['wall_seconds'] <= 60:
            raise ValueError('Fixed verification wall cap must be 1–60 seconds')
        total += _validate_source(check['source'], check['entrypoint'])
        _validate_runtime(check['runtime'], installation, live)
        paths = check['candidate_paths']
        if (not isinstance(paths, list) or not 1 <= len(paths) <= 64
                or not all(isinstance(name, str) for name in paths) or len(set(paths)) != len(paths)):
            raise ValueError('Fixed verification requires unique exact candidate paths')
        for name in paths:
            relative(name)
        total += _validate_cases(check['cases'])
        cases_count += len(check['cases'])
    if total > SOURCE_BYTES or cases_count > 32:
        raise ValueError('Fixed verification exceeds aggregate source/case bytes or 32 cases')
    capacity(checks, ARTIFACT_BYTES, 'Fixed verification declaration', reserve=RESULT_RESERVE)
    return checks


def snapshot(project: dict, *, revision: int | None = None) -> dict | None:
    registration = project.get('registration')
    if registration is None or 'trusted_checks' not in registration['definition']:
        return None
    checks = validate_checks(registration['definition']['trusted_checks'])
    value = {'format': 'fixed-text-verification', 'project': project['id'],
             'project_revision': project['revision'] if revision is None else revision,
             'registration_sha256': registration['sha256'], 'checks': checks}
    return {**value, 'sha256': sha(value)}


def validate_snapshot(value: dict, *, owner: dict | None = None) -> dict:
    require_fields(value, ('format', 'project', 'project_revision', 'registration_sha256', 'checks', 'sha256'), 'Fixed verification snapshot')
    require_check_id(value['project'])
    require_digest(value['registration_sha256'])
    if (value['format'] != 'fixed-text-verification' or type(value['project_revision']) is not int
            or value['project_revision'] < 1 or value['sha256'] != sha({key: item for key, item in value.items() if key != 'sha256'})):
        raise ValueError('Fixed verification snapshot identity mismatch')
    validate_checks(value['checks'])
    if owner is not None and any(value[key] != owner[key] for key in
                                 ('project', 'project_revision', 'registration_sha256')):
        raise ValueError('Fixed verification owner differs from its original budget scope')
    return value
