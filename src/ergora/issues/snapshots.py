"""Shared project-scoped snapshot reads for issue and task use cases."""

import json
import re
from dataclasses import dataclass

from ergora.issues import identity as issue_sources
from ergora.issues.identity import validate_snapshot
from ergora.storage import candidate_exports
from ergora.storage.assets import canonical_sha256 as sha
from ergora.storage.state import State


@dataclass(frozen=True)
class ExportCandidate:
    task_id: str
    run_id: str
    candidate_sha: str

    def checked_status(self, state: State, project_id: str) -> dict:
        exported = candidate_exports.export_status(state, project_id, self.task_id)
        if (exported['status'] != 'exported' or exported['run_id'] != self.run_id
                or exported['candidate_sha'] != self.candidate_sha):
            raise ValueError('Candidate association requires the exact original exported run and candidate')
        return exported


def exported_source_candidate(state: State, project: dict, binding: dict,
                              candidate: ExportCandidate) -> tuple[dict, dict]:
    """Bind the selected task ID, run ID and candidate SHA for observations and writebacks."""
    task_id = candidate.task_id
    created = candidate_exports.creation(state, project['id'], task_id)
    original = candidate_exports.show(state, project['id'], task_id)
    envelope = original.get('admission_envelope', {})
    if created['status'] != 'published' or 'issue_source' not in envelope:
        raise ValueError('Candidate association requires a published original v7 source task')
    saved = envelope['issue_source']
    if saved != snapshot(state, project['id'], saved['sha256']):
        raise ValueError('Task source differs from its saved original snapshot')
    issue_sources.bind_snapshot(saved, project['id'], binding, original['spec']['request']['tracker'])
    exported = candidate.checked_status(state, project['id'])
    facts = {key: exported[key] for key in ('intent_sha256', 'workflow_id', 'run_id', 'candidate_sha', 'repo', 'branch', 'lease_released')}
    task = {'id': task_id, 'creation_sha256': created['intent_sha256'], 'compiled_sha256': created['compiled_sha256'],
            'request_sha256': original['request_sha256'], 'profile_sha256': original['profile_sha256'],
            'run_id': candidate.run_id, 'candidate_sha': candidate.candidate_sha, 'export_intent_sha256': exported['intent_sha256'],
            'export_facts_sha256': sha(facts), 'branch': exported['branch']}
    return saved, task


def validate_digest(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
        raise ValueError('Issue record identity must be a SHA256 digest')


def snapshot_from_row(row) -> dict:
    payload = json.loads(row['document'])
    result = {'schema_version': 1, 'sha256': row['sha'], 'first_observed_at': row['first_observed_at'], 'payload': payload}
    validate_snapshot(result)
    if payload['observation']['project']['id'] != row['project']:
        raise ValueError('Saved issue snapshot differs from its project')
    return result


def snapshot(state, project_id: str, digest: str) -> dict:
    state.project(project_id)
    validate_digest(digest)
    with state.connect() as db:
        row = db.execute('SELECT * FROM issue_snapshots WHERE project=? AND sha=?', (project_id, digest)).fetchone()
    if row is None:
        raise ValueError('Unknown issue snapshot in this project')
    return snapshot_from_row(row)
