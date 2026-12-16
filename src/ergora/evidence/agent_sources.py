"""Original Agent artifacts and native source records, without invocation authority.

The native runner and document-correction owner share these immutable readers.
Serializers retain the original native packet identity; fsync confirms existing
material and never publishes a record, starts a process or constructs State.
"""
from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json
from ergora.identity import canonical_json_bytes, sha256_bytes
from ergora.storage.assets import is_link

if TYPE_CHECKING:
    from ergora.storage.state import State

PACKET_BYTES = 10_000_000


class RunNotFound(ValueError):
    """No original run is recorded for the selected project and ID."""


class ArtifactCapacityError(ValueError):
    """The complete original artifact exceeds an observation's byte limit."""


class ArtifactIdentityError(ValueError):
    """An original artifact differs from its recorded identity."""


def observation_failure(error: Exception) -> dict:
    if isinstance(error, FileNotFoundError):
        state = 'missing'
    elif isinstance(error, ArtifactCapacityError):
        state = 'over_capacity'
    elif isinstance(error, ArtifactIdentityError):
        state = 'mismatch'
    elif isinstance(error, OSError):
        state = 'unknown'
    else:
        state = 'invalid'
    return {'state': state, 'error': str(error)}


def sync_descriptor(descriptor: int) -> None:
    """Retry one interrupted idempotent sync on the same already-open object."""
    try:
        os.fsync(descriptor)
    except InterruptedError:
        os.fsync(descriptor)


def record(state: State, project_id: str, run_id: str) -> dict:
    state.project(project_id)
    row = state.read_query(
        lambda db: db.execute("SELECT document FROM agent_runs WHERE project=? AND id=?", (project_id, run_id)).fetchone()
    )
    if row is None:
        raise RunNotFound("Unknown agent run in this project")
    document = parse_json(row[0], "Agent run record", finite=True, bounded=True)
    if not isinstance(document, dict) or document.get("id") != run_id or document.get("project") != project_id:
        raise ValueError("Saved agent run differs from its selected project or run ID")
    return document


def _file_stamp(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _confirm_durable_read(stream, path: Path, before: os.stat_result, directory_stamp, raw: bytes) -> None:
    directory = path.parent
    sync_descriptor(stream.fileno())
    sync_directory_chain(directory)
    stream.seek(0)
    if stream.read(len(raw) + 1) != raw:
        raise ValueError('Run artifact bytes changed during durable confirmation')
    if (_file_stamp(before) != _file_stamp(os.fstat(stream.fileno()))
            or _file_stamp(before) != _file_stamp(path.stat(follow_symlinks=False))
            or directory_stamp != directory_identity(directory)):
        raise ValueError('Run artifact identity changed during durable confirmation')


def artifact(directory: Path, name: str, byte_limit: int, *, confirm_durable: bool = False) -> bytes:
    if is_link(directory) or not directory.is_dir():
        raise ValueError("Run artifacts require an ordinary directory")
    path = directory / name
    if is_link(path):
        raise ValueError("Run artifact requires an ordinary file: " + name)
    details = path.stat()
    if not stat.S_ISREG(details.st_mode):
        raise ValueError("Run artifact requires an ordinary file: " + name)
    directory_stamp = directory_identity(directory) if confirm_durable else None
    stream = (os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb')
              if os.name == 'posix' else path.open('rb'))
    with stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Run artifact requires an ordinary file: " + name)
        if confirm_durable and _file_stamp(before) != _file_stamp(details):
            raise ValueError('Run artifact changed before durable confirmation')
        raw = stream.read(min(byte_limit + 1, before.st_size + 1))
        if len(raw) > byte_limit:
            raise ArtifactCapacityError(f"Complete run artifact exceeds its byte limit: {name} > {byte_limit}")
        if confirm_durable:
            _confirm_durable_read(stream, path, before, directory_stamp, raw)
    return raw


def session_id(value, label='Session ID'):
    contracts.validate(value, {'type': 'string', 'pattern': '^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$'}, label)
    return value


def encode(value):
    raw = canonical_json_bytes(value)
    if len(raw) > PACKET_BYTES:
        raise ValueError(f'Complete encoded session packet exceeds {PACKET_BYTES} bytes; it was not truncated')
    return raw


def sha(value):
    return sha256_bytes(encode(value))


def sync_directory_chain(directory):
    directory_flag = getattr(os, 'O_DIRECTORY', None)
    if directory_flag is None:
        raise ValueError('Durable native sources require platform directory descriptors')
    target = Path(directory)
    descriptor = os.open(target, os.O_RDONLY | directory_flag | os.O_NOFOLLOW)
    try:
        sync_descriptor(descriptor)
    finally:
        os.close(descriptor)
    for parent in target.parents:
        try:
            descriptor = os.open(parent, os.O_RDONLY | directory_flag | os.O_NOFOLLOW)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EPERM, errno.ELOOP, errno.EROFS):
                continue
            raise
        try:
            sync_descriptor(descriptor)
        finally:
            os.close(descriptor)


def packet(directory, name='record.json', *, confirm_durable=False):
    return parse_json(artifact(directory, name, PACKET_BYTES, confirm_durable=confirm_durable).decode('utf-8'),
                      'Native session packet', finite=True, bounded=True)


def turn_folder(state, ident):
    return state.root / 'runs' / (session_id(ident) + '.session-turn')


def session_folder(state, ident):
    return state.root / 'runs' / (session_id(ident) + '.session')


def find_run(state, project, ident):
    row = state.read_query(
        lambda db: db.execute('SELECT document FROM agent_runs WHERE project=? AND id=?', (project, ident)).fetchone()
    )
    if row is None:
        return None
    document = parse_json(row[0], 'Native session run', finite=True, bounded=True)
    if not isinstance(document, dict) or document.get('id') != ident or document.get('project') != project:
        raise ValueError('Saved native session run differs from its selected project or run ID')
    return document


def run_id_exists(state, ident):
    """Check the global allocation without reading any project's run document."""
    return state.read_query(
        lambda db: db.execute('SELECT 1 FROM agent_runs WHERE id=?', (ident,)).fetchone()
    ) is not None


def directory_identity(path):
    details = path.stat(follow_symlinks=False)
    if is_link(path) or not stat.S_ISDIR(details.st_mode):
        raise ValueError('Session requires an ordinary directory')
    return [details.st_dev, details.st_ino]


def request(state, project_id: str, run_id: str) -> dict:
    """Read exact operator submission and effective input from the original turn."""
    session_id(run_id, 'Run ID')
    document = record(state, project_id, run_id)
    if document.get('kind') != 'native-agent-run':
        raise ValueError('Select an original persistent native turn')
    original = packet(turn_folder(state, run_id), 'request.json')
    if (sha(original) != document.get('request_sha256') or original.get('run_id') != run_id
            or original.get('project') != project_id or original.get('session') != document.get('session')
            or original.get('submitted') != document.get('submitted')):
        raise ValueError('Native source differs from its original request/submission')
    prompt = original.get('prompt')
    if not isinstance(prompt, str) or sha256_bytes(prompt.encode('utf-8')) != document.get('prompt_sha256'):
        raise ValueError('Native effective prompt differs from its original identity')
    return {'document': document, 'request': original, 'request_sha256': document['request_sha256'],
            'prompt_sha256': document['prompt_sha256']}


def result(state, project_id: str, run_id: str) -> dict:
    """Read a stopped successful plaintext result; no current admission or resend."""
    source = request(state, project_id, run_id)
    original = source['request']
    final = packet(turn_folder(state, run_id) / 'final', confirm_durable=True)
    if (final.get('id') != run_id or final.get('project') != project_id
            or final.get('session') != original['session']
            or final.get('request_sha256') != source['request_sha256']
            or final.get('submitted') != original['submitted']):
        raise ValueError('Native final differs from its original turn/submission')
    if final.get('status') != 'succeeded' or final.get('execution_stopped') is not True:
        raise ValueError('Native result is not a confirmed stopped success; observe the original turn')
    if original['schema'] is not None:
        raise ValueError('Automatic correction suggestions require an ordinary plaintext native result')
    raw = artifact(state.root / 'runs' / run_id, 'result.txt', 8_388_608, confirm_durable=True)
    if sha256_bytes(raw) != final.get('result_sha256'):
        raise ValueError('Native result differs from its original complete bytes')
    raw.decode('utf-8')
    return {**source, 'final': final, 'result': raw, 'result_sha256': final['result_sha256']}


def records_present(state, run_id: str) -> bool:
    """Cheap liveness of required evidence, never a cached validity/authority verdict."""
    session_id(run_id, 'Run ID')
    selected = (turn_folder(state, run_id) / 'request.json',
                turn_folder(state, run_id) / 'final' / 'record.json',
                state.root / 'runs' / run_id / 'result.txt')
    try:
        return all(not is_link(path) and stat.S_ISREG(path.stat().st_mode) for path in selected)
    except OSError:
        return False
