"""Source-bound proposals; original inputs, memory, versions and adoption stay authoritative."""

import base64
import hashlib
import json
import re
import shutil
import tempfile
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from itertools import pairwise
from pathlib import Path

import ergora.definitions.agents as agent_definitions
import ergora.definitions.bundles as definition_bundles
import ergora.definitions.skills as skill_assets
import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.handoff as handoff
import ergora.improvement.memory as memory
from ergora._paths import DATA_ROOT
from ergora.configuration import validation as contracts
from ergora.definitions import graph_contracts
from ergora.identity import canonical_json_bytes as _encoded
from ergora.identity import canonical_sha256
from ergora.storage.assets import (
    digest_tree,
    inventory_tree,
    manifest_digest,
    publish_directory,
)
from ergora.storage.state import State

BASELINE_LIMIT = 1_048_576
RESULT_LIMIT = 8_388_608

_SCHEMA = json.loads((DATA_ROOT / 'schemas/retrospective-proposal.json').read_bytes())
_CANDIDATE = _SCHEMA['properties']['candidate']['oneOf'][1]
_REQUEST = {
    'type': 'object', 'additionalProperties': False,
    'required': ['schema_version', 'format', 'project', 'objective', 'evidence', 'baseline', 'proposal_schema'],
    'properties': {
        'schema_version': {'const': 1},
        'format': {'const': 'ergora-skill-retrospective-request'},
        'project': {'type': 'string', 'minLength': 1},
        'objective': {'$ref': '#/$defs/text'},
        'proposal_schema': {'const': _SCHEMA},
        'baseline': {
            'type': 'object', 'additionalProperties': False,
            'required': ['name', 'digest', 'head_revision', 'files'],
            'properties': {
                'name': _CANDIDATE['properties']['name'], 'digest': {'$ref': '#/$defs/digest'},
                'head_revision': _SCHEMA['properties']['head_revision'], 'files': _CANDIDATE['properties']['files'],
            },
        },
        'evidence': {
            'type': 'object', 'required': ['sha256', 'artifacts'],
            'properties': {
                'sha256': {'$ref': '#/$defs/digest'},
                'artifacts': {
                    'type': 'array', 'maxItems': 32,
                    'items': {
                        'type': 'object', 'required': ['job_id', 'artifact'],
                        'properties': {
                            'job_id': {'type': 'string'},
                            'artifact': {
                                'type': 'object', 'required': ['name', 'sha256'],
                                'properties': {'name': {'type': 'string'}, 'sha256': {'$ref': '#/$defs/digest'}},
                            },
                        },
                    },
                },
            },
        },
    },
    '$defs': _SCHEMA['$defs'],
}
_MEMORY_SCHEMA = json.loads((DATA_ROOT / 'schemas/retrospective-memory-proposal.json').read_bytes())
_MEMORY_REQUEST = deepcopy(_REQUEST)
_MEMORY_REQUEST['properties'].update({
    'format': {'const': 'ergora-memory-retrospective-request'}, 'proposal_schema': {'const': _MEMORY_SCHEMA},
    'baseline': {
        'type': 'object', 'additionalProperties': False, 'required': ['record', 'digest', 'observed_at'],
        'properties': {
            'digest': {'$ref': '#/$defs/digest'}, 'observed_at': {'type': 'string', 'minLength': 1},
            'record': {'oneOf': [{'type': 'null'}, {
                'type': 'object', 'additionalProperties': False,
                'required': ['project', 'id', 'revision', 'text', 'source', 'observed', 'status'],
                'properties': {
                    'project': {'type': 'string', 'minLength': 1}, 'id': {'type': 'string', 'minLength': 1},
                    'revision': {'type': 'integer', 'minimum': 1}, 'text': {'$ref': '#/$defs/memory_text'},
                    'source': {'type': 'object', 'additionalProperties': False, 'required': ['uri', 'revision'],
                               'properties': {key: {'type': 'string', 'pattern': '\\S'} for key in ('uri', 'revision')}},
                    'observed': {'type': 'string', 'minLength': 1}, 'status': {'const': 'active'},
                    'expires_at': {'type': 'string', 'minLength': 1},
                },
            }]},
        },
    },
})
_MEMORY_REQUEST['$defs'] = _MEMORY_SCHEMA['$defs']
_MEMORY_REQUEST['properties']['evidence']['required'].append('packet_sha256')
_MEMORY_REQUEST['properties']['evidence']['properties']['packet_sha256'] = {'$ref': '#/$defs/digest'}

_WORKFLOW_SCHEMA = json.loads((DATA_ROOT / 'schemas/retrospective-workflow-proposal.json').read_bytes())
_WORKFLOW_REQUEST = deepcopy(_MEMORY_REQUEST)
_WORKFLOW_REQUEST['$defs'] = _WORKFLOW_SCHEMA['$defs']
_WORKFLOW_REQUEST['properties'].update({
    'format': {'const': 'ergora-workflow-retrospective-request'}, 'proposal_schema': {'const': _WORKFLOW_SCHEMA},
    'baseline': {
        'type': 'object', 'additionalProperties': False,
        'required': ['digest', 'manifest_digest', 'directories', 'definition', 'next_version', 'files'],
        'properties': {
            'digest': {'$ref': '#/$defs/digest'}, 'definition': {'type': 'object'},
            'manifest_digest': {'$ref': '#/$defs/digest'},
            'directories': {'type': 'array', 'maxItems': 1000, 'uniqueItems': True,
                            'items': {'type': 'string', 'minLength': 1, 'maxLength': 4096}},
            'next_version': contracts.WORKFLOW_DEFINITION['properties']['version'],
            'files': {key: value for key, value in _CANDIDATE['properties']['files'].items() if key != 'required'},
        },
    },
})


def read_baseline_files(directory: Path, files: dict) -> dict:
    """Read complete bounded UTF-8 material against an original tree inventory."""
    selected, remaining = {}, BASELINE_LIMIT
    for name, details in files.items():
        with (directory / name).open('rb') as stream:
            raw = stream.read(remaining + 1)
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError('Complete retrospective baseline exceeds 1 MiB; select a smaller target')
        if hashlib.sha256(raw).hexdigest() != details['sha256']:
            raise ValueError('Retrospective baseline changed during reading')
        if b'\0' in raw:
            raise ValueError('Retrospective baselines require UTF-8 text without NUL')
        selected[name] = {'text': raw.decode('utf-8'), 'executable_bits': details['executable_bits']}
    return selected


def _file_manifest(files: dict, name: str) -> dict:
    """Validate proposed ordinary-file content without writing or executing it."""
    manifest = {}
    paths = []
    for path, value in files.items():
        portable = definition_bundles.relative_path(path, 'Retrospective Skill')
        if '.git' in portable.parts or '\0' in value['text']:
            raise ValueError('Retrospective Skills require ordinary UTF-8 files without .git or NUL')
        manifest[path] = {'sha256': hashlib.sha256(value['text'].encode('utf-8')).hexdigest(),
                          'executable_bits': value['executable_bits']}
        paths.append((tuple(part.casefold() for part in portable.parts), portable.parts))
    paths.sort()
    for (before, spelling), (after, next_spelling) in pairwise(paths):
        if after[:len(before)] == before:
            raise ValueError('Retrospective Skill paths have a case collision or file/directory conflict')
        for offset, (left, right) in enumerate(zip(before, after, strict=False)):
            if left != right:
                break
            if spelling[offset] != next_spelling[offset]:
                raise ValueError('Retrospective Skill directory prefixes require consistent portable spelling')
    skill_assets.validate_skill_metadata(manifest, files['SKILL.md']['text'], name,
                                         'Candidate Skill metadata must preserve the selected name')
    return manifest


def prepare(state: State, project_id: str, packet: Path, selection: list[dict], *, packet_sha256: str,  # noqa: PLR0913, RUF100 - public call signature
            name: str, digest: str, head_revision: int, objective: str, manifest: Path, instance: str,
            destination: Path, max_prompt_bytes: int) -> dict:
    """Freeze selected evidence and the current complete baseline into an original leaf input."""
    state.project(project_id)
    contracts.validate(objective, _SCHEMA['$defs']['text'], 'Retrospective objective')
    evidence = handoff.evidence(packet, selection, sha256=packet_sha256)
    if evidence['index']['project'] != project_id:
        raise ValueError('Retrospective evidence belongs to a different project')
    baseline = skill_assets.get(state, project_id, digest)
    if baseline['name'] != name:
        raise ValueError('Retrospective baseline belongs to a different Skill')
    files = read_baseline_files(Path(baseline['path']), baseline['files'])
    if manifest_digest(_file_manifest(files, name)) != digest:
        raise ValueError('Retrospective baseline differs from the original Skill identity')
    skill_assets.get(state, project_id, digest)
    # Observe the head after complete source I/O; an earlier preview is not a lease.
    head = next((item for item in skill_assets.versions(state, project_id, heads_only=True)['active']
                 if item['name'] == name), None)
    if head is None or head['digest'] != digest or head['revision'] != head_revision:
        raise ValueError('Active Skill changed; select its current digest and head revision')
    task = {'schema_version': 1, 'format': 'ergora-skill-retrospective-request', 'project': project_id,
            'objective': objective, 'evidence': evidence,
            'baseline': {'name': name, 'digest': digest, 'head_revision': head_revision, 'files': files},
            'proposal_schema': _SCHEMA}
    return workflow_definitions.prepare_input_from_manifest(manifest, instance, _encoded(task),
                                                             destination, max_prompt_bytes)


def _read_request(source: Path, request_schema: dict | None = None, *,
                  project_id: str | None = None, input_digest: str | None = None) -> tuple[dict, dict]:
    """Verify complete original input bytes before interpreting a retrospective request."""
    prepared = workflow_definitions.inspect_input(source, material=True)
    task = definition_bundles.read_json(Path(prepared['path']) / 'task.txt', prepared['request']['task_sha256'])
    if request_schema is None:
        request_schema = next((schema for schema in (_REQUEST, _MEMORY_REQUEST, _WORKFLOW_REQUEST)
                               if isinstance(task, dict) and task.get('format') == schema['properties']['format']['const']), None)
        if request_schema is None:
            raise ValueError('Input does not contain a supported retrospective request')
    contracts.validate(task, request_schema, 'Frozen retrospective request')
    if project_id is not None and task['project'] != project_id:
        raise ValueError('Retrospective input belongs to a different project')
    if input_digest is not None and prepared['digest'] != input_digest:
        raise ValueError('Retrospective input differs from the explicitly selected digest')
    return prepared, task


def inspect_input(source: Path, *, project_id: str) -> dict:
    """Read an existing complete retrospective input for its explicitly selected project."""
    prepared, task = _read_request(source, project_id=project_id)
    return {**prepared, 'retrospective_request': task}


def _read_proposal(source: Path, result: Path, result_sha256: str | None,
                   request_schema: dict, proposal_schema: dict, **request_identity: str | None) -> tuple[dict, dict, dict, dict, str]:
    """Read one bounded original result and its complete frozen request for either target."""
    prepared, task = _read_request(source, request_schema, **request_identity)
    with result.open('rb') as stream:
        raw = stream.read(RESULT_LIMIT + 1)
    if len(raw) > RESULT_LIMIT:
        raise ValueError('Retrospective result exceeds 8 MiB')
    observed_sha256 = hashlib.sha256(raw).hexdigest()
    if result_sha256 is not None and result_sha256 != observed_sha256:
        raise ValueError('Retrospective result differs from the expected original bytes')
    outer = definition_bundles.parse_json(raw.decode('utf-8-sig'), 'Retrospective result')
    leaf = next(item for item in prepared['composition']['instances'] if item['path'] == prepared['request']['instance'])
    agent_definitions.validate_result(outer, agent_definitions.result_schema(['response'], leaf['role'] == 'reviewer'))
    proposal = definition_bundles.parse_json(outer['artifacts']['response'], 'Retrospective proposal')
    contracts.validate(proposal, proposal_schema, 'Retrospective proposal')
    return prepared, task, outer, proposal, observed_sha256


def _check_sources(task: dict, proposal: dict) -> None:
    """Check complete evidence identities and the proposal's exact selected citations."""
    baseline, evidence = task['baseline'], task['evidence']
    if canonical_sha256({key: value for key, value in evidence.items() if key != 'sha256'}) != evidence['sha256']:
        raise ValueError('Frozen retrospective evidence differs from its declared selection identity')
    if proposal['evidence_sha256'] != evidence['sha256'] or proposal['baseline_digest'] != baseline['digest']:
        raise ValueError('Retrospective proposal differs from its frozen source or baseline')
    selected = {(item['job_id'], item['artifact']['name'], item['artifact']['sha256']) for item in evidence['artifacts']}
    for observation in proposal['observations']:
        if any((ref['job_id'], ref['name'], ref['sha256']) not in selected for ref in observation['citations']):
            raise ValueError('Retrospective citation is absent from the complete selected evidence')
    if proposal['candidate'] is not None and not proposal['observations']:
        raise ValueError('A retrospective candidate requires source-cited observations')


def _checked_proposal(source: Path, result: Path, result_sha256: str | None, *,
                      project_id: str | None = None, input_digest: str | None = None) -> tuple[dict, dict]:
    """Validate once and retain the parsed Skill proposal for either inspection or export."""
    prepared, task, outer, proposal, observed_sha256 = _read_proposal(
        source, result, result_sha256, _REQUEST, _SCHEMA, project_id=project_id, input_digest=input_digest)
    _check_sources(task, proposal)
    baseline = task['baseline']
    if manifest_digest(_file_manifest(baseline['files'], baseline['name'])) != baseline['digest']:
        raise ValueError('Frozen retrospective baseline differs from its declared Skill identity')
    if proposal['head_revision'] != baseline['head_revision']:
        raise ValueError('Retrospective proposal differs from its frozen source or baseline')
    candidate = proposal['candidate']
    candidate_digest = None
    if candidate is not None:
        if candidate['name'] != baseline['name']:
            raise ValueError('Candidate Skill must preserve its selected baseline name')
        candidate_digest = manifest_digest(_file_manifest(candidate['files'], candidate['name']))
    checked = {'schema_version': 1, 'format': 'ergora-skill-retrospective-check',
            'input_digest': prepared['digest'], 'result_sha256': observed_sha256,
            'candidate_digest': candidate_digest, 'content_changed': candidate_digest not in (None, baseline['digest']),
            'quality_evaluated': False, 'adoption_authorized': False, 'origin_authenticated': False,
            'verification_scope': 'frozen_input_and_declared_candidate_links',
            'request': task, 'agent_result': outer}
    return checked, proposal


def check(source: Path, result: Path, *, result_sha256: str | None = None,
          project_id: str | None = None, input_digest: str | None = None) -> dict:
    """Check declared links against frozen bytes; never import, score or adopt a proposal."""
    return _checked_proposal(source, result, result_sha256, project_id=project_id, input_digest=input_digest)[0]


def _export_location(source: Path, destination: Path) -> Path:
    destination = destination.expanduser().absolute()
    if destination.resolve().is_relative_to(source.expanduser().resolve()):
        raise ValueError('Retrospective export cannot change its frozen input directory')
    if destination.exists() or destination.is_symlink():
        raise ValueError('Choose a new retrospective export directory')
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination


def export(source: Path, result: Path, destination: Path, *, result_sha256: str, candidate_digest: str,  # noqa: PLR0913, RUF100 - public call signature
           project_id: str | None = None, input_digest: str | None = None) -> dict:
    """Explicitly export a selected complete candidate; original owners still evaluate and adopt."""
    checked, proposal = _checked_proposal(source, result, result_sha256, project_id=project_id, input_digest=input_digest)
    candidate = proposal['candidate']
    if candidate is None:
        raise ValueError('Retrospective has no Skill candidate to export')
    if checked['candidate_digest'] != candidate_digest:
        raise ValueError('Retrospective candidate differs from the explicitly selected digest')
    destination = destination.expanduser().absolute()
    if destination.name != candidate['name']:
        raise ValueError('Export directory name must match the Skill name')
    destination = _export_location(source, destination)
    with tempfile.TemporaryDirectory(prefix='.retrospective-skill-', dir=destination.parent) as temporary:
        staged = Path(temporary) / candidate['name']
        staged.mkdir(mode=0o700)
        for name, file in candidate['files'].items():
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(file['text'].encode('utf-8'))
            path.chmod(0o600 | file['executable_bits'])
        if digest_tree(staged)[0] != candidate_digest:
            raise ValueError('Exported Skill cannot preserve the selected complete content and execution bits')
        publish_directory(staged, destination)
    return {'schema_version': 1, 'format': 'ergora-skill-retrospective-export',
            'input_digest': checked['input_digest'], 'result_sha256': checked['result_sha256'],
            'baseline': {key: checked['request']['baseline'][key] for key in ('name', 'digest', 'head_revision')},
            'candidate_digest': candidate_digest, 'destination': str(destination),
            'quality_evaluated': False, 'adoption_authorized': False, 'origin_authenticated': False}


def prepare_memory(state: State, project_id: str, packet: Path, selection: list[dict], *, packet_sha256: str,  # noqa: PLR0913, RUF100 - public call signature
                   memory_id: str | None, revision: int, objective: str, manifest: Path, instance: str,
                   destination: Path, max_prompt_bytes: int) -> dict:
    """Freeze a complete current valid memory or an explicit new-record baseline."""
    contracts.validate(objective, _SCHEMA['$defs']['text'], 'Retrospective objective')
    evidence = handoff.evidence(packet, selection, sha256=packet_sha256)
    if evidence['index']['project'] != project_id:
        raise ValueError('Retrospective evidence belongs to a different project')
    # Observe after source I/O. This snapshot is not a lease on future validity.
    catalog = memory.catalog(state, project_id)
    record = None
    if memory_id is not None:
        selected = next((item for item in catalog['records'] if item['record']['id'] == memory_id), None)
        if selected is None or selected['validity'] != 'valid' or selected['record']['revision'] != revision:
            raise ValueError('Selected memory changed, expired or was deleted; select a current valid revision')
        record = selected['record']
    elif revision != 0:
        raise ValueError('A new memory retrospective requires revision zero')
    baseline = {'record': record, 'observed_at': catalog['observed_at'],
                'digest': canonical_sha256({'project': project_id, 'record': record})}
    task = {'schema_version': 1, 'format': 'ergora-memory-retrospective-request', 'project': project_id,
            'objective': objective, 'evidence': evidence, 'baseline': baseline, 'proposal_schema': _MEMORY_SCHEMA}
    return workflow_definitions.prepare_input_from_manifest(manifest, instance, _encoded(task), destination, max_prompt_bytes)


def _checked_memory(source: Path, result: Path, result_sha256: str | None, *,
                    project_id: str | None = None, input_digest: str | None = None) -> tuple[dict, dict]:
    prepared, task, outer, proposal, observed_sha256 = _read_proposal(
        source, result, result_sha256, _MEMORY_REQUEST, _MEMORY_SCHEMA, project_id=project_id, input_digest=input_digest)
    _check_sources(task, proposal)
    baseline, evidence = task['baseline'], task['evidence']
    record = baseline['record']
    if (canonical_sha256({'project': task['project'], 'record': record}) != baseline['digest']
            or (record is not None and record['project'] != task['project'])
            or evidence['index']['project'] != task['project']):
        raise ValueError('Frozen retrospective memory differs from its declared project or baseline identity')
    candidate = proposal['candidate']
    save, candidate_digest = None, None
    if candidate is not None:
        save = {'text': candidate['text'],
                'source': {'uri': 'ergora-handoff:sha256:' + evidence['packet_sha256'], 'revision': evidence['sha256']},
                'memory_id': record['id'] if record else None, 'expected_revision': record['revision'] if record else 0}
        candidate_digest = canonical_sha256({'baseline_digest': baseline['digest'], 'save': save})
    return {'schema_version': 1, 'format': 'ergora-memory-retrospective-check',
            'input_digest': prepared['digest'], 'result_sha256': observed_sha256, 'candidate_digest': candidate_digest,
            'content_changed': candidate is not None and (record is None or candidate['text'] != record['text']),
            'save': save, 'quality_evaluated': False, 'adoption_authorized': False, 'origin_authenticated': False,
            'verification_scope': 'frozen_input_and_declared_candidate_links', 'request': task, 'agent_result': outer}, proposal


def check_memory(source: Path, result: Path, *, result_sha256: str | None = None,
                 project_id: str | None = None, input_digest: str | None = None) -> dict:
    """Verify declared memory proposal links offline, independently of current State."""
    return _checked_memory(source, result, result_sha256, project_id=project_id, input_digest=input_digest)[0]


def export_memory(source: Path, result: Path, destination: Path, *, result_sha256: str, candidate_digest: str,  # noqa: PLR0913, RUF100 - public call signature
                  project_id: str | None = None, input_digest: str | None = None) -> dict:
    """Export text and exact original-save coordinates, without saving or renewing memory."""
    checked, proposal = _checked_memory(source, result, result_sha256, project_id=project_id, input_digest=input_digest)
    if proposal['candidate'] is None:
        raise ValueError('Retrospective has no memory candidate to export')
    if checked['candidate_digest'] != candidate_digest:
        raise ValueError('Retrospective candidate differs from the explicitly selected digest')
    destination = _export_location(source, destination)
    text = checked['save']['text'].encode('utf-8')
    receipt = {'schema_version': 1, 'format': 'ergora-memory-retrospective-export',
               'project': checked['request']['project'], 'input_digest': checked['input_digest'],
               'result_sha256': checked['result_sha256'], 'candidate_digest': candidate_digest,
               'baseline': checked['request']['baseline'], 'destination': str(destination),
               'save': {key: value for key, value in checked['save'].items() if key != 'text'},
               'text_file': 'memory.txt', 'text_sha256': hashlib.sha256(text).hexdigest(),
               'expiry_policy': 'original_save_default_preserves_previous_limit',
               'quality_evaluated': False, 'adoption_authorized': False, 'origin_authenticated': False}
    with tempfile.TemporaryDirectory(prefix='.retrospective-memory-', dir=destination.parent) as temporary:
        staged = Path(temporary) / 'candidate'
        staged.mkdir(mode=0o700)
        for name, raw in {'memory.txt': text, 'receipt.json': _encoded(receipt)}.items():
            path = staged / name
            path.write_bytes(raw)
            path.chmod(0o600)
        publish_directory(staged, destination)
    return receipt


def prepare_workflow(state: State, project_id: str, packet: Path, selection: list[dict], *, packet_sha256: str,  # noqa: PLR0913, RUF100 - public call signature
                     target_manifest: Path, target_digest: str, next_version: str, objective: str,
                     manifest: Path, instance: str, destination: Path, max_prompt_bytes: int) -> dict:
    """Freeze an operator-selected complete target graph for a bounded root revision."""
    state.project(project_id)
    contracts.validate(objective, _SCHEMA['$defs']['text'], 'Retrospective objective')
    contracts.validate(next_version, contracts.WORKFLOW_DEFINITION['properties']['version'], 'Next workflow version')
    evidence = handoff.evidence(packet, selection, sha256=packet_sha256)
    if evidence['index']['project'] != project_id:
        raise ValueError('Retrospective evidence belongs to a different project')
    checked = workflow_definitions.inspect_manifest(target_manifest, material=True)
    if checked['digest'] != target_digest:
        raise ValueError('Retrospective target differs from the explicitly selected manifest digest')
    root = checked['manifest']['root']
    definition = workflow_definitions.library(Path(checked['path']) / 'assets').get(root['id'], root['version'])['definition']
    if next_version == definition['version']:
        raise ValueError('Select a new immutable workflow version')
    before = inventory_tree(Path(checked['path']), label='Retrospective manifest', max_directories=1000, max_depth=48)
    _, files, directories = before
    frozen = read_baseline_files(Path(checked['path']), files)
    if (manifest_digest(files) != target_digest or
            workflow_definitions.inspect_manifest(target_manifest)['digest'] != target_digest or
            inventory_tree(Path(checked['path']), label='Retrospective manifest', max_directories=1000, max_depth=48) != before):
        raise ValueError('Retrospective target manifest changed during reading')
    task = {'schema_version': 1, 'format': 'ergora-workflow-retrospective-request', 'project': project_id,
            'objective': objective, 'evidence': evidence, 'proposal_schema': _WORKFLOW_SCHEMA,
            'baseline': {'digest': canonical_sha256({'manifest_digest': target_digest, 'directories': directories}),
                         'manifest_digest': target_digest, 'directories': directories,
                         'definition': definition, 'next_version': next_version, 'files': frozen}}
    return workflow_definitions.prepare_input_from_manifest(manifest, instance, _encoded(task), destination, max_prompt_bytes)


def _required_outputs(root: dict) -> set[str]:
    return root["outputs"].keys() - set(root.get("completion", {}).get("optional_outputs", ()))


def port_providers(graph: dict, consumer: str = "root", *, flow_map: str | None = None,
                   include_optional: bool = False) -> dict[tuple, str]:
    """Resolve public outputs, leaf inputs or a required FlowMap through nested scopes and joins."""
    nodes = {n["path"]: n for n in graph["instances"]}
    result = {}

    def visit(parent, source, fields):
        if "fields" in source:
            for name, binding in source["fields"].items():
                visit(parent, binding, (*fields, name))
        elif "input" in source:
            if parent == "root":
                result[fields, "input", source["input"]] = parent
            else:
                visit(nodes[parent]["parent"], nodes[parent]["inputs"][source["input"]], fields)
        else:
            resolve(parent + "/" + source["node"], source["output"], fields)

    def resolve(path, port, fields):
        node = nodes[path]
        if node["kind"] == "workflow":
            visit(path, node["outputs"][port], fields)
        elif node["kind"] == "join":
            for dependency in node["depends_on"]:
                for name in nodes[dependency]["outputs"]:
                    resolve(dependency, name, (*fields, dependency, name))
        else:
            approval = node.get("role") == "reviewer" and node.get("review_requirement", "required") == "required"
            result[fields, "approval" if approval else node["kind"], port] = path

    node = nodes[consumer]
    if flow_map is not None:
        # A FlowMap names an enclosing workflow input, independently of the leaf's task port.
        visit(node["parent"], {"input": flow_map}, (flow_map,))
    elif consumer == "root":
        for name in node["outputs"] if include_optional else _required_outputs(node):
            visit("root", node["outputs"][name], (name,))
    else:
        for name, binding in node["inputs"].items():
            visit(node["parent"], binding, (name,))
    return result


def _flow_map_obligations(composition: dict, graph) -> dict:
    nodes = {node["path"]: node for node in composition["instances"]}
    obligations = {}
    for leaf in graph.leaves:
        path = leaf["path"]
        if port := nodes[path].get("required_flow_map"):
            providers = port_providers(composition, path, flow_map=port)
            sources = {source: (nodes[source].get("ref"), nodes[source].get("role"), nodes[source].get("capability"),
                                source in graph.ancestry[path]) for source in providers.values() if source != "root"}
            obligations[path] = (leaf["role"], leaf["ref"], port, providers, sources)
    return obligations


def _review_obligations(composition: dict, leaves: list[dict], ancestry: dict, outputs: dict) -> Counter:
    """A reviewer attached to an unrelated branch cannot cover the public result or writer."""
    instances = {n["path"]: n for n in composition["instances"]}
    optional = {path for n in instances.values() for path in n.get("completion", {}).get("continue_after_failure", ())}
    writers = {leaf["path"] for leaf in leaves if "ref" in leaf and not leaf["readonly_safe"]}
    obligations = Counter()
    for reviewer in leaves:
        if not graph_contracts.is_required_reviewer(reviewer):
            continue
        path = reviewer["path"]
        if any(path == p or path.startswith(p + "/") for p in optional):
            continue
        producers = [leaf for leaf in leaves if leaf["path"] in ancestry[path] and "ref" in leaf and leaf["role"] != "reviewer"]
        if any(not graph_contracts.is_independent_reviewer(leaf, reviewer) for leaf in producers):
            raise ValueError("A producer cannot supply its own independent verification")
        check = (reviewer.get("required_host_check"), instances[path].get("required_flow_map"))
        obligations[check, "required"] += 1
        if producers:
            obligations[check, "producer"] += 1
        if any(graph_contracts.is_workspace_writer_leaf(p) for p in producers):
            obligations[check, "writer"] += 1
        # A final independent approval must still cover every side-effecting agent.
        if writers and writers <= ancestry[path]:
            obligations[check, "all_writers"] += 1
        received = set(port_providers(composition, path).values())
        for field, provider in outputs.items():
            if provider == path or provider in ancestry[path]:
                obligations[check, field] += 1
            if provider in received:
                obligations[check, field, "received"] += 1
    return obligations


def _check_leaf_authority(old: list[dict], new: list[dict], additions: tuple) -> None:
    previous = {leaf["path"]: leaf for leaf in old}
    tools = Counter(leaf["capability"] for leaf in old if "capability" in leaf)
    if Counter(leaf["capability"] for leaf in new if "capability" in leaf) - tools:
        raise ValueError("Workflow changes external tool authority")
    for leaf in new:
        if "capability" in leaf:
            continue
        path = leaf["path"]
        before = previous.get(path)
        if before and "ref" in before:
            workflow_definitions.within(leaf["permissions"], before["permissions"], path)
        # Renaming a node cannot turn a read-only definition into a writer.
        allowed = [p for p in (*old, *additions) if p.get("ref") == leaf["ref"]]
        if not any(_within_permissions(leaf, prior) for prior in allowed):
            raise ValueError(f"Workflow increases effective leaf authority at {path}")


def _within_permissions(leaf: dict, original: dict) -> bool:
    try:
        workflow_definitions.within(leaf["permissions"], original["permissions"], leaf["path"])
    except ValueError:
        return False
    return True


class SourcePolicyUnavailable(ValueError):
    """The observer has not supplied the original host's complete projection policy."""


def arm_projections(composition: dict, policy: dict) -> dict:
    """Apply source restrictions to the actual arm, excluding deleted default leaves."""
    return {node["path"]: policy.get(node["path"], "default") for node in composition["instances"]
            if node["kind"] in {"agent", "tool"}}


def revision_projections(before: dict, requested: dict | None, *, source: dict | None = None) -> dict:
    """A run-backed trial uses the host's validate_run_projections(run) snapshot, including defaults."""
    leaves = graph_contracts.flatten_composition_leaves(before)
    paths = {leaf["path"] for leaf in leaves}
    if source is None:
        # A standalone manifest has no source run or admission receipts.
        declared = workflow_definitions.preset_leaf_projections_for_root(before["root"], leaves=leaves) or {}
    else:
        declared = source.get("leaf_projections")
        if not isinstance(declared, dict) or declared.keys() != paths:
            raise SourcePolicyUnavailable("Missing complete source-run leaf projections")
    if requested is not None and (not isinstance(requested, dict) or requested.keys() - paths
                                  or any(requested.get(path, mode) != mode for path, mode in declared.items())):
        raise ValueError("Projection differs from the frozen source policy")
    policy = {**declared, **(requested or {})}
    if any(not isinstance(mode, str) or mode not in workflow_definitions.LEAF_PROJECTION_MODES for mode in policy.values()):
        raise ValueError("Invalid frozen source projection")
    return arm_projections(before, policy)


def _check_projections(after, old, new, policy):
    previous = {leaf["path"]: leaf for leaf in old.leaves}
    revised = {leaf["path"]: leaf for leaf in new.leaves}
    protected = {path for path, mode in policy.items() if mode != "default"}
    for path in protected:
        if path not in revised or any(revised[path].get(k) != previous[path].get(k) for k in ("ref", "role")):
            raise ValueError(f"Restricted source projection lost its consumer at {path}")
    for path, leaf in revised.items():
        # An unrestricted alias must not give a protected definition a second, broader input view.
        if (path not in protected and leaf.get("ref") != previous.get(path, {}).get("ref")
                and any(leaf.get("ref") == previous[p].get("ref") for p in protected)):
            raise ValueError("Restricted definition exposed outside its source projection")
    blind = {path for path, mode in policy.items() if mode == "blind_problem_brief"}
    fact_rich = {path for path, mode in policy.items() if mode == "fact_rich_narrative_blind"}
    if not blind and not fact_rich:
        return
    graph_contracts.admit_workflow_topology(
        new.leaves, bindings=after, blind_paths=frozenset(blind), fact_rich_blind_paths=frozenset(fact_rich),
    )
    all_blind = blind | fact_rich
    current = {n["path"]: n for n in after["instances"]}
    for leaf in new.leaves:
        path = leaf["path"]
        if path in blind and (leaf.get("ref") != previous[path].get("ref") or new.ancestry[path] - old.ancestry[path]
                              or graph_contracts.blind_permissions_forbidden(leaf["permissions"])
                              or graph_contracts.has_context_resource(current[path]) or path in after.get("leaf_skills", {})):
            raise ValueError("Workflow weakens blind isolation")
        if path in fact_rich and (leaf.get("ref") != previous[path].get("ref") or new.ancestry[path] - old.ancestry[path]
                                  or graph_contracts.fact_rich_blind_permissions_forbidden(leaf["permissions"])
                                  or graph_contracts.has_context_resource(current[path]) or path in after.get("leaf_skills", {})):
            raise ValueError("Workflow weakens blind isolation")
        if path not in all_blind and any(leaf.get("ref") == previous[p].get("ref") for p in all_blind):
            raise ValueError("Blind definition exposed outside its isolated projection")


def validate_revision(before: dict, after: dict, *, projections: dict | None = None, additions: tuple = (),
                      source: dict | None = None) -> None:
    """Check compiled authority and observable obligations under the same frozen grant."""
    old_root, new_root = (next(n for n in graph["instances"] if n["path"] == "root") for graph in (before, after))
    if before["root"]["id"] != after["root"]["id"] or before["grant"] != after["grant"]:
        raise ValueError("Workflow revision differs from the authorized identity or grant")
    workflow_definitions.within(new_root["permissions"], old_root["permissions"], "root authority")
    if any(value > old_root["limits"][key] for key, value in new_root["limits"].items()):
        raise ValueError("Workflow revision exceeds the authorized resource ceiling")
    if (not _required_outputs(old_root) <= _required_outputs(new_root)
            or new_root["inputs"].keys() - old_root["inputs"].keys()
            or old_root.get("response_contract") != new_root.get("response_contract")):
        raise ValueError("Required externally observable workflow ports or response contract changed")
    original, revised = port_providers(before), port_providers(after)
    if original.keys() - revised.keys():
        raise ValueError("Required output dependency or independent verification source changed")
    old = graph_contracts.verify_compiled_roles(before)
    new = graph_contracts.verify_compiled_roles(after)
    _check_leaf_authority(old.leaves, new.leaves, additions)
    _check_projections(after, old, new, revision_projections(before, projections, source=source))
    required_maps = _flow_map_obligations(before, old)
    revised_maps = _flow_map_obligations(after, new)
    if any(revised_maps.get(path) != obligation for path, obligation in required_maps.items()):
        raise ValueError("Required FlowMap consumer or provider changed")
    expected = _review_obligations(before, old.leaves, old.ancestry, original)
    actual = _review_obligations(after, new.leaves, new.ancestry, revised)
    if expected - actual or any(key in before and key not in after for key in ("trial_roles", "benchmark_roles")):
        raise ValueError("Required independent verification obligation removed")
    # The compiler validates each reference and its full transitive closure, including unused branches.
    authorized_refs = [node["ref"] for node in additions]
    if not set(map(canonical_sha256, workflow_definitions.bundle_references(after)[:-1])) <= set(
            map(canonical_sha256, (*workflow_definitions.bundle_references(before)[:-1], *authorized_refs))):
        raise ValueError("Workflow references a dependency outside the frozen closure")


def _workflow_snapshot(baseline: dict) -> dict:
    files, total = {}, 0
    for name, item in baseline['files'].items():
        raw = item['text'].encode('utf-8')
        total += len(raw)
        if total > BASELINE_LIMIT:
            raise ValueError('Complete retrospective baseline exceeds 1 MiB')
        if b'\0' in raw:
            raise ValueError('Retrospective baselines require UTF-8 text without NUL')
        files[name] = {'content_base64': base64.b64encode(raw).decode('ascii'), 'executable_bits': item['executable_bits']}
    if canonical_sha256({key: baseline[key] for key in ('manifest_digest', 'directories')}) != baseline['digest']:
        raise ValueError('Frozen workflow files and directories differ from the baseline identity')
    return {'digest': baseline['manifest_digest'], 'files': files}


def _check_resource_changes(changes: dict, original: dict, definition: dict) -> None:
    for operation in changes['operations']:
        if operation['op'] == 'write':
            raw = base64.b64decode(operation['content_base64'], validate=True)
            raw.decode('utf-8')
            if b'\0' in raw:
                raise ValueError('Workflow retrospective writes require UTF-8 text without NUL')
        path = operation['path']
        targets = [r for r in original['definition']['resources']
                   if path == r['path'] or (r['kind'] == 'skill' and path.startswith(r['path'] + '/'))]
        if not targets:
            raise ValueError('Workflow resource changes must stay within declared root resources')
        if operation['op'] == 'write' and not any(
                all(r[k] == t[k] for k in ('kind', 'path', 'id')) for t in targets for r in definition['resources']):
            raise ValueError('Workflow writes must address the authorized root resource declarations')


@contextmanager
def _workflow_proposal(source: Path, result: Path, result_sha256: str | None, *,
                       project_id: str | None = None, input_digest: str | None = None):
    """Original restore/revise/compiler own all scratch material and graph validation."""
    prepared, task, outer, proposal, observed_sha256 = _read_proposal(
        source, result, result_sha256, _WORKFLOW_REQUEST, _WORKFLOW_SCHEMA, project_id=project_id, input_digest=input_digest)
    _check_sources(task, proposal)
    baseline = task['baseline']
    if task['evidence']['index']['project'] != task['project']:
        raise ValueError('Frozen retrospective evidence belongs to a different project')
    snapshot = _workflow_snapshot(baseline)
    with tempfile.TemporaryDirectory(prefix='.retrospective-workflow-') as temporary:
        restored = workflow_definitions.restore_manifest(snapshot, Path(temporary) / 'manifest')
        for name in baseline['directories']:
            (Path(restored['path']) / definition_bundles.relative_path(name, 'Retrospective directory')).mkdir(parents=True, exist_ok=True)
        if inventory_tree(Path(restored['path']), label='Retrospective manifest', max_directories=1000, max_depth=48)[2] != baseline['directories']:
            raise ValueError('Frozen workflow directory inventory is incomplete or noncanonical')
        restored = workflow_definitions.inspect_manifest(Path(restored['path']), material=True)
        root = restored['manifest']['root']
        library = workflow_definitions.library(Path(restored['path']) / 'assets')
        original = library.get(root['id'], root['version'])
        if baseline['definition'] != original['definition'] or baseline['next_version'] == root['version']:
            raise ValueError('Frozen retrospective root differs from its complete manifest or selected new version')
        candidate, revision, compiled = proposal['candidate'], None, None
        if candidate is not None:
            definition = candidate['definition']
            contracts.validate(definition, contracts.WORKFLOW_DEFINITION, 'Candidate workflow')
            if definition['version'] != baseline['next_version'] or definition['id'] != root['id']:
                raise ValueError('Workflow proposal differs from the selected identity or version')
            workflow_definitions.within(definition['permissions'], original['definition']['permissions'], 'root authority')
            args = (root['id'], root['version'], root['digest'], candidate['definition'])
            changes = candidate['resource_changes']
            _check_resource_changes(changes, original, definition)
            refs = workflow_definitions.bundle_references(restored["composition"])
            if any(node["ref"] not in refs for node in definition["nodes"] if "ref" in node):
                raise ValueError("An authorized dependency pin is required for every node reference")
            revision = library.revise(*args, resource_changes=changes, preview_resources=True)
            library.revise(root['id'], root['version'], root['digest'], revision['definition'],
                           resource_changes=changes, accepted_candidate=revision['candidate'], publish=True)
            skill_root = library.root / "leaf-skills" if restored["composition"].get("leaf_skills") else None
            compiled = workflow_definitions.preview(library.root, root['id'], baseline['next_version'],
                                                    restored['manifest']['grant'], leaf_skill_root=skill_root)
            validate_revision(restored["composition"], compiled)
        checked = {'schema_version': 1, 'format': 'ergora-workflow-retrospective-check',
                   'input_digest': prepared['digest'], 'result_sha256': observed_sha256,
                   'candidate_digest': revision['digest'] if revision else None, 'revision_preview': revision,
                   'candidate_preview_sha256': compiled['preview_sha256'] if compiled else None,
                   'quality_evaluated': False, 'adoption_authorized': False, 'origin_authenticated': False,
                   'verification_scope': 'frozen_input_and_original_scratch_revision_with_frozen_grant',
                   'request': task, 'agent_result': outer}
        yield checked, library


def check_workflow(source: Path, result: Path, *, result_sha256: str | None = None,
                   project_id: str | None = None, input_digest: str | None = None) -> dict:
    """Check offline using private temporary files; never publish into a user's library."""
    with _workflow_proposal(source, result, result_sha256, project_id=project_id, input_digest=input_digest) as (checked, _):
        return checked


def export_workflow(source: Path, result: Path, destination: Path, *, result_sha256: str, candidate_digest: str,  # noqa: PLR0913, RUF100 - public call signature
                    project_id: str | None = None, input_digest: str | None = None) -> dict:
    """Export a complete selected root bundle for the original explicit import/selection."""
    with _workflow_proposal(source, result, result_sha256, project_id=project_id, input_digest=input_digest) as (checked, library):
        if checked['candidate_digest'] is None:
            raise ValueError('Retrospective has no workflow candidate to export')
        if checked['candidate_digest'] != candidate_digest:
            raise ValueError('Retrospective candidate differs from the explicitly selected digest')
        destination = _export_location(source, destination)
        baseline = checked['request']['baseline']
        with tempfile.TemporaryDirectory(prefix='.retrospective-workflow-export-', dir=destination.parent) as temporary:
            staged = Path(temporary) / 'bundle'
            library.export(baseline['definition']['id'], baseline['next_version'], staged)
            publish_directory(staged, destination)
        return {'schema_version': 1, 'format': 'ergora-workflow-retrospective-export',
                'input_digest': checked['input_digest'], 'result_sha256': checked['result_sha256'],
                'baseline_digest': baseline['digest'], 'candidate_digest': candidate_digest,
                'baseline_manifest_digest': baseline['manifest_digest'], 'baseline_directories': baseline['directories'],
                'candidate_directories': checked['revision_preview']['candidate']['directories'],
                'definition': checked['revision_preview']['definition'], 'destination': str(destination),
                'candidate_preview_sha256': checked['candidate_preview_sha256'],
                'quality_evaluated': False, 'adoption_authorized': False, 'origin_authenticated': False}


def _editable_resources(definition: dict) -> set[str]:
    return {r["path"] for r in definition["resources"] if r["kind"] == "instructions"} | {
        r["path"] + "/SKILL.md" for r in definition["resources"] if r["kind"] == "skill"}


def _markdown_body_start(lines: list[str]) -> int:
    if lines and lines[0].rstrip("\r\n") == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
        if end is None:
            raise ValueError("Unterminated Markdown frontmatter")
        return end + 1
    return 0


def _sections(text: str):
    """Yield exact source spans, leaving metadata, BOM and fenced examples intact."""
    lines = text.removeprefix("\ufeff").splitlines(keepends=True)
    start = _markdown_body_start(lines)
    heading = None
    seen = set()
    fence = ""
    for i in range(start, len(lines)):
        line = lines[i].rstrip("\r\n")
        if fence:
            if re.fullmatch(r" {0,3}" + fence[0] + "{" + str(len(fence)) + r",}[ \t]*", line):
                fence = ""
            continue
        marker = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if marker:
            fence = marker.group(1)
            continue
        match = re.fullmatch(r" {0,3}##(?:[ \t]+(.*)|$)", line)
        if match:
            title = re.sub(r"(?:^|[ \t]+)#+$", "", (match.group(1) or "").strip()).strip()
            if not title or title in seen:
                raise ValueError("Section deletion requires unique nonempty headings")
            before = "".join(lines[start:i])
            if before.strip():
                yield heading, before
            heading, start = title, i
            seen.add(title)
    before = "".join(lines[start:])
    if before.strip():
        yield heading, before


def _optional_node_units(definition: dict, slots):
    nodes = {n["id"]: n for n in definition["nodes"]}
    if not isinstance(slots, dict):
        raise ValueError("Expected a mapping of optional workflow nodes")
    for name, slot in sorted(slots.items()):
        if not isinstance(slot, dict) or not isinstance(slot.get("node"), dict) or slot["node"].get("id") != name:
            raise ValueError("Optional node selector differs from its declared node ID")
        if name in nodes:
            if nodes[name] != slot["node"]:
                raise ValueError("Optional node differs from its declared before image")
            yield {"selector": {"optional_node": name, "before_sha256": canonical_sha256(slot)},
                   "patch": {"operation": "remove", "optional_node": name}}


def ablation_units(manifest: Path, spec: dict, *, baseline: Path | None = None, implicit: bool = False) -> list[dict]:
    """Inventory one-unit deletions from the complete candidate in stable source order."""
    checked = workflow_definitions.inspect_manifest(manifest)
    root = checked["manifest"]["root"]
    original = workflow_definitions.library(manifest / "assets").get(root["id"], root["version"])
    definition = original["definition"]
    paths = spec.get("editable_text", [])
    editable = _editable_resources(definition)
    declared = set(editable)
    if baseline is not None:
        incumbent = workflow_definitions.inspect_manifest(baseline)["manifest"]["root"]
        prior = workflow_definitions.library(baseline / "assets").get(incumbent["id"], incumbent["version"])
        declared.update(_editable_resources(prior["definition"]))
    if (not isinstance(paths, list) or len(set(paths)) != len(paths)
            or not set(paths) <= declared or root["id"] != spec["workflow"]):
        raise ValueError("Ablation inventory differs from the declared editable root resources")
    units = []
    for path in sorted(editable.intersection(paths)):
        text = (Path(original["path"]) / path).read_bytes().decode()
        try:
            sections = list(_sections(text))
        except ValueError:
            if implicit:
                continue  # Ambiguous headings cannot supply a diagnostic section selector.
            raise
        for heading, before in sections:
            if text.count(before) != 1 or original["files"][path]["executable_bits"]:
                if implicit:
                    continue
                raise ValueError("Section deletion needs an unambiguous editable before image")
            units.append({"selector": {"path": path, "section": heading,
                                       "before_sha256": hashlib.sha256(before.encode()).hexdigest()},
                          "patch": {"path": path, "before": before, "after": ""}})
    units.extend(_optional_node_units(definition, spec.get("optional_nodes", {})))
    return units


def scheduled_probes(baseline: Path, candidate: Path, spec: dict, *, simplified: bool) -> list[dict]:
    """Resolve only the host's chosen probes. An explicit subtraction needs no extra deletion sweep."""
    selected = spec.get("subtraction_probes")
    if selected == [] or (selected is None and (simplified or "pairs" not in spec)):
        return []
    units = ablation_units(candidate, spec, baseline=baseline, implicit=selected is None)
    if selected is not None:
        if not isinstance(selected, list) or len(set(map(canonical_sha256, selected))) != len(selected):
            raise ValueError("Expected unique subtraction probe selectors")
        choices = {canonical_sha256(unit["selector"]): unit for unit in units}
        if any(canonical_sha256(selector) not in choices for selector in selected):
            raise ValueError("Subtraction probe differs from its declared before image")
        return [choices[canonical_sha256(selector)] for selector in selected]
    # Paired suites with editable surfaces can screen one changed section and one adjacent
    # control, preferring a declared optional leaf. No unbounded enumeration of replay arms.
    original = workflow_definitions.inspect_manifest(baseline)["manifest"]["root"]
    before = workflow_definitions.library(baseline / "assets").get(original["id"], original["version"])
    bundle = Path(before["path"])
    changed = control = None
    for unit in units:
        patch = unit["patch"]
        if "optional_node" in patch:
            control = unit
            break
        source = bundle / patch["path"]
        if not source.is_file() or patch["before"].encode() not in source.read_bytes():
            changed = changed or unit
        else:
            control = control or unit
    return [unit for unit in (changed, control) if unit is not None]


def _update_text_resources(bundle, definition, name, raw, remove_empty) -> None:
    # A headingless instruction is one unit. Its empty declaration cannot compile.
    if remove_empty:
        matching = [r for r in definition["resources"] if r["path"] == name]
        if len(matching) != 1 or matching[0]["kind"] != "instructions":
            raise ValueError("Empty text would also remove protected material")
        definition["resources"].remove(matching[0])
        (bundle / name).unlink()
    for resource in definition["resources"]:
        if resource["path"] == name:
            resource["sha256"] = hashlib.sha256(raw).hexdigest()
        elif resource["path"] + "/SKILL.md" == name:
            resource["digest"] = digest_tree(bundle / resource["path"])[0]


def _apply_text_patch(bundle, original, definition, patch, spec) -> None:
    name, before, after = (patch[k] for k in ("path", "before", "after"))
    eligible = _editable_resources(definition)
    if name not in eligible.intersection(spec.get("editable_text", ())) or original["files"][name]["executable_bits"]:
        raise ValueError("Patch target is outside declared editable instruction or Skill text")
    text = (bundle / name).read_bytes().decode()
    if (not isinstance(before, str) or not isinstance(after, str) or not before or before == after
            or text.count(before) != 1 or "\0" in after):
        raise ValueError("An unambiguous edit with its exact before image is required")
    revised = text.replace(before, after, 1)
    raw = revised.encode()
    if len(raw) > BASELINE_LIMIT:
        raise ValueError("Candidate text exceeds capacity")
    (bundle / name).write_bytes(raw)
    _update_text_resources(bundle, definition, name, raw, not revised.removeprefix("\ufeff").strip() and not after)


def _rewire_optional_ports(nodes, slot, operation) -> None:
    node, consumers = slot["node"], slot["consumers"]
    name = node["id"]
    ports = slot.get("ports", {})
    if not isinstance(ports, dict) or not ports.keys() <= set(consumers):
        raise ValueError("Optional-node port wiring requires declared consumers")
    for consumer, port in ports.items():
        target = nodes[consumer]
        if target.get("ref", {}).get("kind") != "agent" or target["role"] == "reviewer" or "required_flow_map" in target:
            raise ValueError("Optional nodes cannot replace a protected review or verifier input")
        bypass = node["inputs"]["task"]
        connected = {"node": name, "output": "result"}
        before, after = (connected, bypass) if operation == "remove" else (bypass, connected)
        if target["inputs"].get(port) != before:
            raise ValueError("Optional-node port differs from the exact before image")
        target["inputs"][port] = deepcopy(after)


def _apply_node_patch(state, scratch, definition, patch, slots) -> None:
    slot = slots.get(patch["optional_node"])
    if not isinstance(slot, dict):
        raise ValueError("Node is outside the suite's declared optional nodes")
    node, consumers = slot["node"], slot["consumers"]
    nodes = {n["id"]: n for n in definition["nodes"]}
    name = node["id"]
    if (name != patch["optional_node"] or node.get("ref", {}).get("kind") != "agent" or node["role"] == "reviewer"
            or set(node) != {"id", "depends_on", "inputs", "permissions", "ref", "role"}
            or node["permissions"]["write"] or node["permissions"]["shell"] or node["permissions"]["network"]
            or not set(consumers) <= nodes.keys() or name in consumers
            or any(nodes[c].get("operation") == "tool" for c in consumers)
            or any(not set(node["depends_on"]) <= set(nodes[c]["depends_on"]) for c in consumers)
            or any(v.get("node") == name for v in definition["outputs"].values())):
        raise ValueError("Optional node would change protected gates, outputs or authority")
    _rewire_optional_ports(nodes, slot, patch["operation"])
    if patch["operation"] == "remove" and nodes.get(name) == node:
        if {k for k, n in nodes.items() if name in n["depends_on"]} != set(consumers):
            raise ValueError("Optional-node wiring differs from the declared before image")
        definition["nodes"].remove(nodes[name])
        for consumer in consumers:
            nodes[consumer]["depends_on"].remove(name)
    elif patch["operation"] == "add" and name not in nodes:
        ref = node["ref"]
        if state is None:
            raise ValueError("Adding a node requires its installed definition")
        agent = agent_definitions.library(state.root).get(ref["id"], ref["version"])
        agent_definitions.library(scratch).import_bundle(Path(agent["path"]), expected_digest=ref["digest"])
        definition["nodes"].append(deepcopy(node))
        for consumer in consumers:
            nodes[consumer]["depends_on"].append(name)
    else:
        raise ValueError("Optional-node operation differs from its before image")


def observer_candidate(state: State | None, manifest: Path, scratch: Path, patch: dict, spec: dict,
                       *, source: dict | None = None) -> dict:
    checked = workflow_definitions.inspect_manifest(manifest, material=True)
    root = checked["manifest"]["root"]
    # Revision, compilation and publication happen against a private copy of the original assets.
    shutil.copytree(manifest / "assets", scratch, symlinks=True)
    library = workflow_definitions.library(scratch)
    original = library.get(root["id"], root["version"])
    definition = deepcopy(original["definition"])
    if original["digest"] != root["digest"] or root["id"] != spec["workflow"]:
        raise ValueError("Replay target differs from the selected workflow")
    major, minor, number = root["version"].split(".")
    definition["version"] = f"{major}.{minor}.{int(number) + 1}"
    bundle = scratch.parent / "revision"
    library.export(root["id"], root["version"], bundle)
    edits = patch["edits"] if set(patch) == {"edits"} else [patch]
    if not isinstance(edits, list) or not edits:
        raise ValueError("Expected one nonempty candidate change set")
    additions = []
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("Invalid observer edit")
        if set(edit) == {"path", "before", "after"}:
            _apply_text_patch(bundle, original, definition, edit, spec)
        elif set(edit) == {"operation", "optional_node"}:
            _apply_node_patch(state, scratch, definition, edit, spec.get("optional_nodes", {}))
            if edit["operation"] == "add":
                additions.append(spec["optional_nodes"][edit["optional_node"]]["node"])
        elif set(edit) == {"nodes"}:
            definition["nodes"] = deepcopy(edit["nodes"])
        elif set(edit) == {"nodes", "outputs"}:
            definition.update(deepcopy(edit))
        else:
            raise ValueError("Observer response contains an unsupported edit")
    (bundle / "workflow.json").write_bytes(_encoded(definition) + b"\n")
    library.import_bundle(bundle)
    skill_root = scratch / "leaf-skills" if checked["composition"].get("leaf_skills") else None
    candidate = workflow_definitions.prepare_manifest(scratch, root["id"], definition["version"], checked["manifest"]["grant"],
                                                       scratch.parent / "candidate-manifest", leaf_skill_root=skill_root)
    compiled = workflow_definitions.inspect_manifest(Path(candidate["path"]), material=True, include_inventory=True)
    validate_revision(checked["composition"], compiled["composition"], projections=spec.get("leaf_projections"), source=source,
                      additions=tuple(additions))
    return compiled


def observer_source(state, project, run, snapshot, spec, read):  # noqa: PLR0913, RUF100 - public call signature
    telemetry = read(state, project, run, snapshot)
    root = telemetry["root"]
    if (telemetry["project"] != project or telemetry["run"] != run or root["digest"] != snapshot
            or root["id"] != spec["workflow"]):
        raise ValueError("Telemetry does not belong to the selected run and snapshot")
    current = workflow_definitions.library(state.root).lookup(root["id"], root["version"])
    if (current["digest"] if current else telemetry.get("frozen_incumbent")) != snapshot:
        raise ValueError("Installed workflow differs from the selected snapshot")
    checked = workflow_definitions.inspect_manifest(Path(telemetry["manifest"]), material=True, include_inventory=True)
    if checked["manifest"]["root"] != root or checked["digest"] != telemetry["manifest_digest"]:
        raise ValueError("Telemetry differs from the exact frozen workflow manifest")
    revision_projections(checked["composition"], spec.get("leaf_projections"), source=telemetry)
    return telemetry, checked
