"""Bind an original issue snapshot to the recorded local export."""

from dataclasses import dataclass

from ergora.issues import identity as issue_sources
from ergora.issues import snapshots as issue_snapshots
from ergora.storage import candidate_exports
from ergora.storage.assets import canonical_sha256 as sha
from ergora.storage.state import State


@dataclass(frozen=True)
class _Export:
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
                              *selection: *tuple[str, str, str], **fields) -> tuple[dict, dict]:
    """Bind the selected task ID, run ID and candidate SHA for observations and writebacks."""
    candidate = _Export(*selection, **fields)
    task_id = candidate.task_id
    created = candidate_exports.creation(state, project['id'], task_id)
    original = candidate_exports.show(state, project['id'], task_id)
    envelope = original.get('admission_envelope', {})
    if created['status'] != 'published' or 'issue_source' not in envelope:
        raise ValueError('Candidate association requires a published original v7 source task')
    saved = envelope['issue_source']
    if saved != issue_snapshots.snapshot(state, project['id'], saved['sha256']):
        raise ValueError('Task source differs from its saved original snapshot')
    issue_sources.bind_snapshot(saved, project['id'], binding, original['spec']['request']['tracker'])
    exported = candidate.checked_status(state, project['id'])
    facts = {key: exported[key] for key in ('intent_sha256', 'workflow_id', 'run_id', 'candidate_sha', 'repo', 'branch', 'lease_released')}
    task = {'id': task_id, 'creation_sha256': created['intent_sha256'], 'compiled_sha256': created['compiled_sha256'],
            'request_sha256': original['request_sha256'], 'profile_sha256': original['profile_sha256'],
            'run_id': candidate.run_id, 'candidate_sha': candidate.candidate_sha, 'export_intent_sha256': exported['intent_sha256'],
            'export_facts_sha256': sha(facts), 'branch': exported['branch']}
    return saved, task
