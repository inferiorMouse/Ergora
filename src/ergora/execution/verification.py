"""Frozen CPU text observations, independent of application state and executors.

The operator selects all source, cases and expected values before candidate
generation. Programs observe text; only this owner compares their observations.
"""

import base64
import hashlib
import json
import re
from pathlib import Path

from ergora.configuration.verification import (
    ARTIFACT_BYTES,
    OBSERVATION_BYTES,
    capacity,
    require_check_id,
    require_digest,
    require_fields,
    sha,
    value_bytes,
)
from ergora.configuration.verification import (
    CANDIDATE_BYTES as CANDIDATE_BYTES,
)
from ergora.configuration.verification import (
    INTEGER_LIMIT as INTEGER_LIMIT,
)
from ergora.configuration.verification import (
    RESULT_RESERVE as RESULT_RESERVE,
)
from ergora.configuration.verification import (
    SOURCE_BYTES as SOURCE_BYTES,
)
from ergora.configuration.verification import (
    runtime_identity as runtime_identity,
)
from ergora.configuration.verification import snapshot as snapshot
from ergora.configuration.verification import (
    validate_checks as validate_checks,
)
from ergora.configuration.verification import (
    validate_snapshot as validate_snapshot,
)
from ergora.storage.assets import decode_record, inventory_tree, read_raw, relative_input_path
from ergora.storage.assets import manifest_digest as manifest_digest
from ergora.storage.assets import observation_bytes as observation_bytes
from ergora.storage.git import text_blob

relative = relative_input_path


def validate_readback_source(source: dict) -> dict:
    """Validate an exact original-run locator before any native read."""
    require_fields(source, ('task_id', 'run_id', 'event_id', 'candidate_sha', 'receipt_sha256'), 'Verification source')
    task_id, run_id, event_id, candidate = (source[key] for key in ('task_id', 'run_id', 'event_id', 'candidate_sha'))
    if not isinstance(task_id, str) or re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', task_id) is None:
        raise ValueError('Invalid original verification task ID')
    if not isinstance(run_id, str) or not 1 <= len(run_id) <= 128 or run_id.strip() != run_id:
        raise ValueError('Invalid original verification run ID')
    if type(event_id) is not int or not 1 <= event_id <= 10_000:
        raise ValueError('Verification scheduling event ID must be 1–10000')
    if not isinstance(candidate, str) or re.fullmatch('(?:[a-f0-9]{40}|[a-f0-9]{64})', candidate) is None:
        raise ValueError('Verification source requires a full candidate commit ID')
    require_digest(source['receipt_sha256'])
    return source


def validate_fixed_check_source(source: dict) -> dict:
    """Validate a completed receipt locator or a bounded wait for the original Job."""
    fields = ('operation_id', 'request_file_sha256', 'job_sha256', 'candidate_sha')
    waiting = isinstance(source, dict) and 'wait_seconds' in source
    outputs = ('receipt_sha256', 'fixed_results_sha256')
    require_fields(source, fields + (('wait_seconds',) if waiting else outputs), 'Fixed check source')
    validate_fixed_check_locator({key: source[key] for key in fields})
    if waiting:
        seconds = source['wait_seconds']
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ValueError('Fixed check wait must be 1–3600 integer seconds')
    else:
        for key in outputs:
            require_digest(source[key])
    return source


def validate_fixed_check_locator(source: dict) -> dict:
    """Validate the original request identity before terminal proof exists."""
    require_fields(source, ('operation_id', 'request_file_sha256', 'job_sha256', 'candidate_sha'), 'Fixed check locator')
    identifier, candidate = source['operation_id'], source['candidate_sha']
    if not isinstance(identifier, str) or re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', identifier) is None:
        raise ValueError('Invalid original fixed check operation ID')
    if not isinstance(candidate, str) or re.fullmatch('[a-f0-9]{40}', candidate) is None:
        raise ValueError('Fixed check source requires a full SHA-1 candidate commit')
    for key in ('request_file_sha256', 'job_sha256'):
        require_digest(source[key])
    return source


def fixed_check_receipt_name(job_id: str) -> str:
    """Resolve the one registered fixed-check receipt relative to its adapter."""
    if not isinstance(job_id, str) or re.fullmatch(r'check-[a-f0-9]{40}-[a-f0-9]{24}', job_id) is None:
        raise ValueError('Fixed check receipt requires the exact original Job ID')
    return job_id.rsplit('-', 1)[0] + '/' + job_id + '.json'


def subject(document: dict, job_id: str, job_sha256: str, candidate: str, creation_sha256: str) -> dict:
    verification = validate_snapshot(document['verification'])
    return {'task_id': document['legacy_spec']['request']['task_id'], 'job_id': job_id,
            'job_sha256': job_sha256, 'admission_sha256': document['sha256'],
            'creation_sha256': creation_sha256, 'verification_sha256': verification['sha256'],
            'registration_sha256': verification['registration_sha256'], 'candidate_sha': candidate}


def script_input(check_id: str, check: dict, expected_subject: dict, repository: dict) -> dict:
    value = {'format': 'fixed-text-input', 'subject': {**expected_subject, 'check_id': check_id, 'check_sha256': sha(check)},
             'repository': repository, 'cases': [{'id': case['id'], 'input': case['input']} for case in check['cases']]}
    validate_input(value, check_id, check, expected_subject)
    return value


def validate_input(value: dict, ident: str, check: dict, expected_subject: dict) -> None:
    require_fields(value, ('format', 'subject', 'repository', 'cases'), 'Fixed script input')
    if (value['format'] != 'fixed-text-input'
            or value['subject'] != {**expected_subject, 'check_id': ident, 'check_sha256': sha(check)}
            or sha(value['cases']) != sha([{'id': case['id'], 'input': case['input']} for case in check['cases']])):
        raise ValueError('Fixed script input belongs to another check, subject or case set')
    for case in value['cases']:
        value_bytes(case['input'])
    repository = value['repository']
    require_fields(repository, ('candidate', 'blobs', 'scope'), 'Fixed candidate material')
    candidate = repository['candidate']
    require_fields(candidate, ('commit', 'files'), 'Fixed candidate')
    if (candidate['commit'] != expected_subject['candidate_sha'] or set(candidate['files']) != set(check['candidate_paths'])
            or repository['scope'] != check['candidate_paths']):
        raise ValueError('Fixed candidate material must contain every declared exact file and no expansion')
    objects, total = set(), 0
    for item in candidate['files'].values():
        require_fields(item, ('git_object', 'mode'), 'Fixed Git file')
        if item['mode'] not in ('100644', '100755') or re.fullmatch('[a-f0-9]{40}', item['git_object']) is None:
            raise ValueError('Fixed candidate material requires ordinary full Git blob identities')
        objects.add(item['git_object'])
    if set(repository['blobs']) != objects:
        raise ValueError('Fixed candidate blob set differs from its exact file inventory')
    for oid, item in repository['blobs'].items():
        require_fields(item, ('sha256', 'text'), 'Fixed Git blob')
        raw = item['text'].encode('utf-8')
        total += len(raw)
        if (text_blob(raw) != item
                or hashlib.sha1(b'blob ' + str(len(raw)).encode('ascii') + b'\0' + raw, usedforsecurity=False).hexdigest() != oid):
            raise ValueError('Fixed candidate text identity mismatch')
    if total > CANDIDATE_BYTES:
        raise ValueError('Fixed candidate material exceeds its complete text capacity')


def observations(check: dict, raw: bytes | None, returncode: int) -> dict:
    """Keep complete raw evidence even for known malformed or failed output."""
    if raw is not None and len(raw) > OBSERVATION_BYTES:
        raise ValueError('Fixed observations exceed their complete raw capacity')
    result = {'raw_base64': base64.b64encode(raw).decode('ascii') if raw is not None else None,
              'raw_sha256': hashlib.sha256(raw).hexdigest() if raw is not None else None,
              'comparisons': [], 'failure': None, 'passed': False}
    if returncode != 0:
        result['failure'] = 'Fixed process exited with code ' + str(returncode)
        return result
    try:
        if raw is None:
            raise ValueError('Confirmed terminal has no observations')
        value = decode_record(raw)
        require_fields(value, ('observations',), 'Fixed observations')
        items = value['observations']
        if not isinstance(items, list):
            raise ValueError('Fixed observations must be a complete array')
        found = {}
        for item in items:
            require_fields(item, ('case_id', 'value'), 'Fixed observation')
            require_check_id(item['case_id'])
            value_bytes(item['value'])
            if item['case_id'] in found:
                raise ValueError('Duplicate fixed observation case')
            found[item['case_id']] = item['value']
        if set(found) != {case['id'] for case in check['cases']}:
            raise ValueError('Fixed observations omit or add required cases')
        result['comparisons'] = [{'case_id': case['id'], 'expected': case['expected'], 'observed': found[case['id']],
                                  'matches': value_bytes(case['expected']) == value_bytes(found[case['id']])}
                                 for case in check['cases']]
        result['passed'] = all(item['matches'] for item in result['comparisons'])
        if not result['passed']:
            result['failure'] = 'Fixed observations differ from the frozen expected values'
    except (ValueError, TypeError, KeyError, UnicodeError) as error:
        result['comparisons'] = []
        result['passed'] = False
        result['failure'] = str(error)
    return result


def process_binding(input_value: dict) -> dict:
    return {'kind': 'fixed-text-verification-process', 'subject': input_value['subject'], 'input_sha256': sha(input_value)}


def process_command(check: dict, output: Path) -> list[str]:
    return [check['runtime']['executable'], '-I', '-B', '-S', str(output / 'source' / check['entrypoint']),
            str(output / 'input.json'), str(output / 'observations.json')]


def process_name(binding: dict) -> str:
    job_sha256 = binding['subject']['job_sha256']
    require_digest(job_sha256)
    return 'af-oracle-' + job_sha256 + '-' + sha(binding)


def _ordinary_report(report: dict, verification: dict, expected_subject: dict, state: Path, require_pass: bool) -> None:
    """Join original scope/baseline evidence without re-executing its checks."""
    require_fields(report, ('candidate_sha', 'scope', 'commands', 'baseline_commands', 'baseline_regression', 'verification'),
            'Complete check-results')
    task_id, job_id = expected_subject['task_id'], expected_subject['job_id']
    record = decode_record(read_raw(state / 'ergora/task-creations' / (task_id + '.intent.json'), 16 * 1_048_576))
    document = record['files']['task.spec.json']
    if (sha(record) != expected_subject['creation_sha256'] or document['sha256'] != expected_subject['admission_sha256']
            or sha(document['verification']) != sha(verification)):
        raise ValueError('Check-results differ from the original creation/admission')
    spec = record['files']['compiled.json']['spec']
    base = state / 'workspaces' / task_id / 'jobs' / job_id
    scope = report['scope']
    require_fields(scope, ('schema_version', 'check', 'status', 'task_id', 'request_sha256', 'profile_sha256',
        'spec_sha256', 'policy_sha256', 'base_sha', 'candidate_sha', 'allowed_paths', 'protected_paths',
        'changed_files', 'changed_text_lines', 'binary_paths', 'files', 'violations', 'coverage'), 'Original scope result')
    if (sha(scope) != sha(decode_record(read_raw(base / 'output/scope.json')))
            or type(scope['schema_version']) is not int or scope['schema_version'] != 1 or scope['check'] != 'scope'
            or scope['task_id'] != task_id or scope['candidate_sha'] != expected_subject['candidate_sha']
            or scope['request_sha256'] != spec['request_sha256'] or scope['profile_sha256'] != spec['profile_sha256']
            or scope['spec_sha256'] != sha(spec) or scope['base_sha'] != spec['request']['repository']['base_sha']
            or scope['allowed_paths'] != spec['request']['input']['allowed_paths']
            or not isinstance(scope['violations'], list) or scope['status'] != ('FAIL' if scope['violations'] else 'PASS')):
        raise ValueError('Scope result differs from its original candidate/spec or outcome')
    baseline = decode_record(read_raw(state / 'tasks' / task_id / 'baseline-checks.json'))
    if sha(report['baseline_commands']) != sha(baseline):
        raise ValueError('Check-results differ from the original baseline commands')
    selected = {}
    for ident in spec['profile']['required_checks']:
        if ident in ('scope', 'baseline-regression'):
            continue
        template = record['files']['project.json']['checks'][ident]
        # This is the original commands() template key, not executable-source
        # provenance. Inventory and verify legitimately map different repos.
        key = hashlib.sha256(json.dumps(template).encode()).hexdigest()[:16]
        selected.setdefault(key, {'template': template, 'checks': []})['checks'].append(ident)
    inventory_id = task_id + '-' + sha({'stage': 'inventory'})[:24]
    for label, checkout in (('commands', base / 'checkout'),
                            ('baseline_commands', state / 'workspaces' / task_id / 'jobs' / inventory_id / 'checkout')):
        commands = report[label]
        if not isinstance(commands, dict) or set(commands) != set(selected):
            raise ValueError('Ordinary check commands differ from the frozen required profile')
        for key, command in commands.items():
            require_fields(command, ('command', 'exit_code', 'log', 'checks'), 'Ordinary command result')
            expected = [arg.replace('{repo}', str(checkout)) for arg in selected[key]['template']]
            if (command['command'] != expected or command['checks'] != selected[key]['checks']
                    or type(command['exit_code']) is not int or not isinstance(command['log'], str)):
                raise ValueError('Ordinary command result differs from its frozen template or checks')
    ordinary_passed = all(item['exit_code'] == 0 for item in report['commands'].values())
    if type(report['baseline_regression']) is not bool or report['baseline_regression'] != ordinary_passed:
        raise ValueError('Baseline regression flag contradicts the candidate command outcomes')
    if require_pass and (scope['status'] != 'PASS' or not ordinary_passed):
        raise ValueError('Required original scope or ordinary checks did not pass')


def validate_report(report: dict, verification: dict, expected_subject: dict, *, process_root: Path, require_pass: bool = True) -> dict:
    """Consume actual trusted artifacts and original process records at every join."""
    validate_snapshot(verification)
    capacity(report, ARTIFACT_BYTES, 'Complete check-results', compact=True)
    _ordinary_report(report, verification, expected_subject, process_root.parent, require_pass)
    if report['candidate_sha'] != expected_subject['candidate_sha']:
        raise ValueError('Fixed results differ from the required checks or original subject')
    state = process_root.parent
    base = state / 'workspaces' / expected_subject['task_id'] / 'jobs' / expected_subject['job_id']
    fence = state / 'fences' / (expected_subject['task_id'] + '.json')
    _validate_fixed_results(report['verification'], verification, expected_subject, process_root, base, fence, require_pass)
    return report


def validate_fixed_report(report: dict, verification: dict, expected_subject: dict, *,
                          process_root: Path, workspace: Path, fence: Path, require_pass: bool = True) -> dict:
    """Validate a report whose receipt covers only the authorized fixed checks."""
    require_fields(report, ('schema_version', 'kind', 'candidate_sha', 'verification'), 'Independent fixed check results')
    if (type(report['schema_version']) is not int or report['schema_version'] != 1
            or report['kind'] != 'fixed-candidate-check-results'
            or report['candidate_sha'] != expected_subject['candidate_sha']):
        raise ValueError('Independent fixed results differ from the exact candidate')
    validate_snapshot(verification)
    # The original immutable JSON publisher includes a trailing newline.
    capacity(report, ARTIFACT_BYTES, 'Independent fixed check results', reserve=1, compact=True)
    _validate_fixed_results(report['verification'], verification, expected_subject, process_root, workspace, fence, require_pass)
    return report


def _validate_fixed_results(fixed, verification, expected_subject, process_root, base, fence, require_pass):
    require_fields(fixed, ('subject', 'required_checks', 'checks', 'passed'), 'Fixed verification results')
    if (fixed['subject'] != expected_subject
            or fixed['required_checks'] != sorted(verification['checks']) or set(fixed['checks']) != set(verification['checks'])):
        raise ValueError('Fixed results differ from the required checks or original subject')
    total = 0
    for ident, check in verification['checks'].items():
        item = fixed['checks'][ident]
        require_fields(item, ('input', 'input_sha256', 'process', 'observations'), 'Fixed check result')
        validate_input(item['input'], ident, check, expected_subject)
        if sha(item['input']) != item['input_sha256']:
            raise ValueError('Fixed result input identity mismatch')
        binding = process_binding(item['input'])
        process = item['process']
        require_fields(process, ('name', 'request', 'started', 'terminal'), 'Fixed process evidence')
        name = process_name(binding)
        if process['name'] != name:
            raise ValueError('Fixed process name differs from its full subject digest')
        for record_name in ('request', 'started', 'terminal'):
            original = decode_record(read_raw(process_root / name / (record_name + '.json')))
            if sha(original) != sha(process[record_name]):
                raise ValueError('Fixed process evidence differs from its original ' + record_name)
        request, started, terminal = (process[key] for key in ('request', 'started', 'terminal'))
        if (request['binding'] != binding or started['binding'] != binding or terminal['binding'] != binding
                or request['name'] != name or started['name'] != name or terminal['name'] != name
                or started['request_sha256'] != sha(request) or terminal['request_sha256'] != sha(request)
                or request['writable'] is not False or request['model'] is not None
                or type(terminal['returncode']) is not int
                or type(request['timeout']) not in (int, float) or not 1 <= request['timeout'] <= check['wall_seconds']):
            raise ValueError('Fixed process lost its original request/input binding')
        output = Path(request['output'])
        if (output != base / 'output' / name or Path(request['checkout']) != base / 'checkout'
                or request['fence'] != str(fence)):
            raise ValueError('Fixed process moved outside its original verify Job')
        owner = decode_record(read_raw(base / 'budget/owner.json'))
        if (request['deadline'] != owner['verification_deadline']
                or any(owner[key] != expected_subject[key] for key in ('job_id', 'job_sha256', 'admission_sha256'))):
            raise ValueError('Fixed process cutoff differs from its original Job owner')
        command = process_command(check, output)
        if request['command'] != command or started['command'] != command:
            raise ValueError('Fixed process command differs from the frozen isolated entrypoint')
        if (sha(decode_record(read_raw(output / 'input.json'))) != item['input_sha256']
                or inventory_tree(output / 'source', label='Fixed source')[0] != check['source']['digest']):
            raise ValueError('Fixed process source or input differs from its frozen contract')
        raw = item['observations']['raw_base64']
        raw = base64.b64decode(raw, validate=True) if raw is not None else None
        try:
            original_raw = read_raw(output / 'observations.json', OBSERVATION_BYTES)
        except FileNotFoundError:
            original_raw = None
        if original_raw != raw:
            raise ValueError('Fixed result differs from its complete original output bytes')
        total += len(raw) if raw is not None else 0
        if sha(item['observations']) != sha(observations(check, raw, terminal['returncode'])):
            raise ValueError('Fixed result comparison differs from the complete original observations')
    if total > OBSERVATION_BYTES:
        raise ValueError('Fixed observations exceed aggregate raw capacity')
    passed = all(item['observations']['passed'] for item in fixed['checks'].values())
    if type(fixed['passed']) is not bool or fixed['passed'] != passed or (require_pass and not passed):
        raise ValueError('Required fixed verification did not pass')


def job_subject(document: dict, job: dict, state: Path) -> dict:
    """Join the original creation bytes; no live registration or State lookup."""
    task_id = document['legacy_spec']['request']['task_id']
    if not isinstance(task_id, str) or re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', task_id) is None:
        raise ValueError('Invalid original fixed verification task ID')
    record = decode_record(read_raw(state / 'ergora/task-creations' / (task_id + '.intent.json'), 16 * 1_048_576))
    fixed = validate_snapshot(document['verification'])
    if (type(record.get('schema_version')) is not int or record['schema_version'] != 1
            or not isinstance(record.get('definition'), dict)
            or type(record['definition'].get('schema_version')) is not int
            or record['definition']['schema_version'] != 1
            or 'composition' not in record['definition'] or 'budget' not in record['definition']
            or record['project'] != fixed['project']
            or record['project_revision'] != fixed['project_revision']
            or record['registration_sha256'] != fixed['registration_sha256']
            or sha(record['files']['task.spec.json']) != sha(document)
            or sha(record['files']['project.json']['trusted_checks']) != sha(fixed['checks'])):
        raise ValueError('Fixed verification differs from the complete original creation')
    return subject(document, job['job_id'], job['job_sha256'], job['context']['expected_candidate_sha'], sha(record))


def read_report(raw: bytes, verification: dict, expected_subject: dict, *, process_root: Path, require_pass: bool = True) -> dict:
    if len(raw) > ARTIFACT_BYTES:
        raise ValueError('Complete check-results exceed their encoded capacity')
    return validate_report(decode_record(raw), verification, expected_subject, process_root=process_root, require_pass=require_pass)
