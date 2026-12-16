"""Improvement, retrospective, memory, skill, evaluation, and research HTTP routes."""

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Query
from pydantic import Field

import ergora.definitions.skills as skill_assets
import ergora.evidence.handoff as handoff
import ergora.improvement.document_corrections as document_corrections
import ergora.improvement.evaluation as evaluation
import ergora.improvement.memory as memory
import ergora.improvement.research as research
import ergora.improvement.retrospectives as retrospectives
import ergora.improvement.skill_adoption as skills
from ergora.configuration import catalog
from ergora.interfaces.http.http_models import Payload, RevisionPayload
from ergora.operations import tools
from ergora.storage.state import State


class HandoffEvidencePayload(Payload):
    packet: str
    packet_sha256: str
    selection: list[dict] = Field(default_factory=list)


class RetrospectivePreparePayload(HandoffEvidencePayload):
    objective: str
    manifest: str
    instance: str
    destination: str
    max_prompt_bytes: int = Field(strict=True)

    def arguments(self) -> dict:
        values = self.model_dump()
        for name in ('packet', 'manifest', 'destination'):
            values[name] = Path(values[name])
        return values


class SkillRetrospectivePreparePayload(RetrospectivePreparePayload):
    name: str
    digest: str
    head_revision: int = Field(strict=True)


class MemoryRetrospectivePreparePayload(RetrospectivePreparePayload):
    memory_id: str | None
    revision: int = Field(strict=True)


class WorkflowRetrospectivePreparePayload(RetrospectivePreparePayload):
    target_manifest: str
    target_digest: str
    next_version: str

    def arguments(self) -> dict:
        values = super().arguments()
        values['target_manifest'] = Path(values['target_manifest'])
        return values


class RetrospectiveInputPayload(Payload):
    directory: str


class RetrospectiveResultPayload(RetrospectiveInputPayload):
    input_digest: str
    result: str
    result_sha256: str

    def arguments(self) -> dict:
        values = self.model_dump()
        values['source'] = Path(values.pop('directory'))
        values['result'] = Path(values['result'])
        return values


class RetrospectiveExportPayload(RetrospectiveResultPayload):
    candidate_digest: str
    destination: str

    def arguments(self) -> dict:
        values = super().arguments()
        values['destination'] = Path(values['destination'])
        return values


class DocumentCorrectionApplyPayload(Payload):
    revision: int = Field(strict=True, ge=1)
    candidate_digest: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    base_sha256: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    scope_sha256: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    confirm: bool = Field(strict=True)


class DocumentCorrectionWithdrawPayload(Payload):
    reason: str = Field(strict=True, min_length=1, max_length=65536, pattern=r"\S")


class MemoryPayload(RevisionPayload):
    revision: int = Field(default=0, strict=True)
    text: str
    source: dict[str, str]
    id: str | None = None
    expires_at: str | None = None


class RestorePayload(RevisionPayload):
    from_revision: int = Field(strict=True)


class ImportPayload(Payload):
    directory: str
    hypothesis: str = "Imported candidate"


class AdoptPayload(RevisionPayload):
    baseline_run: str
    candidate_run: str
    reason: str


class RollbackPayload(RevisionPayload):
    name: str
    digest: str
    reason: str


class EvaluationPayload(Payload):
    digest: str
    suite: str


class ResearchPayload(Payload):
    urls: list[str]
    id: str | None = None
    max_bytes: int = Field(default=1_000_000, strict=True)
    timeout: int = Field(default=30, strict=True)
    allow_private: bool = False


class ReviewPayload(RevisionPayload):
    status: Literal["reviewed", "dismissed"]
    reason: str


def _register_retrospective_inputs_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/handoff/evidence")
    def handoff_evidence(project_id: str, body: HandoffEvidencePayload):
        state.project(project_id)
        selected = handoff.evidence(Path(body.packet), body.selection, sha256=body.packet_sha256)
        if selected["index"]["project"] != project_id:
            raise ValueError("Handoff evidence belongs to a different project")
        return selected

    @router.post("/api/projects/{project_id}/retrospectives/skills/prepare")
    def prepare_skill_retrospective(project_id: str, body: SkillRetrospectivePreparePayload):
        return retrospectives.prepare(state, project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/memories/prepare")
    def prepare_memory_retrospective(project_id: str, body: MemoryRetrospectivePreparePayload):
        return retrospectives.prepare_memory(state, project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/workflows/prepare")
    def prepare_workflow_retrospective(project_id: str, body: WorkflowRetrospectivePreparePayload):
        return retrospectives.prepare_workflow(state, project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/inputs/inspect")
    def inspect_retrospective_input(project_id: str, body: RetrospectiveInputPayload):
        state.project(project_id)
        return retrospectives.inspect_input(Path(body.directory), project_id=project_id)


def _register_retrospective_results_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/retrospectives/skills/check")
    def check_skill_retrospective(project_id: str, body: RetrospectiveResultPayload):
        state.project(project_id)
        return retrospectives.check(project_id=project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/memories/check")
    def check_memory_retrospective(project_id: str, body: RetrospectiveResultPayload):
        state.project(project_id)
        return retrospectives.check_memory(project_id=project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/workflows/check")
    def check_workflow_retrospective(project_id: str, body: RetrospectiveResultPayload):
        state.project(project_id)
        return retrospectives.check_workflow(project_id=project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/skills/export")
    def export_skill_retrospective(project_id: str, body: RetrospectiveExportPayload):
        state.project(project_id)
        return retrospectives.export(project_id=project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/memories/export")
    def export_memory_retrospective(project_id: str, body: RetrospectiveExportPayload):
        state.project(project_id)
        return retrospectives.export_memory(project_id=project_id, **body.arguments())

    @router.post("/api/projects/{project_id}/retrospectives/workflows/export")
    def export_workflow_retrospective(project_id: str, body: RetrospectiveExportPayload):
        state.project(project_id)
        return retrospectives.export_workflow(project_id=project_id, **body.arguments())


def _register_document_correction_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/projects/{project_id}/document-corrections/{proposal_id}")
    def inspect_document_correction(project_id: str, proposal_id: str):
        return document_corrections.inspect_proposal(state, project_id, proposal_id)

    @router.get("/api/projects/{project_id}/document-corrections/{proposal_id}/preview")
    def document_correction_preview(project_id: str, proposal_id: str,
                                    candidate_digest: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]):
        preview = document_corrections.get_preview(state, project_id, proposal_id)
        if preview['candidate_digest'] != candidate_digest:
            raise ValueError('Document preview differs from the selected candidate digest')
        return preview

    @router.post("/api/projects/{project_id}/document-corrections/{proposal_id}/apply")
    def apply_document_correction(project_id: str, proposal_id: str, body: DocumentCorrectionApplyPayload):
        preview = document_corrections.get_preview(state, project_id, proposal_id)
        return document_corrections.apply(state, project_id, preview, **body.model_dump())

    @router.post("/api/projects/{project_id}/document-corrections/{proposal_id}/withdraw")
    def withdraw_document_correction(project_id: str, proposal_id: str, body: DocumentCorrectionWithdrawPayload):
        preview = document_corrections.get_preview(state, project_id, proposal_id)
        return document_corrections.withdraw(state, project_id, preview, reason=body.reason)


def _register_memory_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/memories")
    def save_memory(project_id: str, body: MemoryPayload):
        return memory.save(state, project_id, body.text, body.source, body.id, body.revision,
                           **body.model_dump(include={"expires_at"}, exclude_unset=True))

    @router.get("/api/projects/{project_id}/memory-catalog")
    def memory_catalog(project_id: str):
        return memory.catalog(state, project_id)

    @router.delete("/api/projects/{project_id}/memories/{memory_id}")
    def delete_memory(project_id: str, memory_id: str, body: RevisionPayload):
        return memory.delete(state, project_id, memory_id, body.revision)

    @router.get("/api/projects/{project_id}/memories/{memory_id}/history")
    def memory_history(project_id: str, memory_id: str):
        return memory.history(state, project_id, memory_id)

    @router.post("/api/projects/{project_id}/memories/{memory_id}/restore")
    def restore_memory(project_id: str, memory_id: str, body: RestorePayload):
        return memory.restore(state, project_id, memory_id, body.from_revision, body.revision)

    @router.post("/api/projects/{project_id}/memory-sync")
    def sync_memory(project_id: str, rebuild: bool = False):
        return memory.sync(state, project_id, rebuild)

    @router.get("/api/projects/{project_id}/memory-search")
    def search_memory(project_id: str, query: str):
        return memory.search(state, project_id, query)


def _register_skill_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/projects/{project_id}/skills/heads")
    def skill_heads(project_id: str):
        return skill_assets.versions(state, project_id, heads_only=True)

    @router.post("/api/projects/{project_id}/skills/import")
    def import_skill(project_id: str, body: ImportPayload):
        return skill_assets.import_bundle(state, project_id, Path(body.directory), body.hypothesis)

    @router.get("/api/projects/{project_id}/skills/diff")
    def skill_diff(project_id: str, baseline: str, candidate: str):
        return skill_assets.diff(state, project_id, baseline, candidate)

    @router.post("/api/projects/{project_id}/skills/adopt")
    def adopt_skill(project_id: str, body: AdoptPayload):
        return skills.adopt(state, project_id, body.baseline_run, body.candidate_run,
            skill_assets.HeadDecision(body.revision, body.reason))

    @router.post("/api/projects/{project_id}/skills/rollback")
    def rollback_skill(project_id: str, body: RollbackPayload):
        return skill_assets.rollback(state, project_id, body.name, body.digest,
            skill_assets.HeadDecision(body.revision, body.reason))


def _register_evaluation_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/evaluations/suites")
    def register_suite(project_id: str, body: Annotated[dict, Body()]):
        return evaluation.register(state, project_id, body)

    @router.post("/api/projects/{project_id}/evaluations/run")
    def run_evaluation(project_id: str, body: EvaluationPayload):
        return evaluation.evaluate(state, project_id, body.digest, body.suite)

    @router.get("/api/projects/{project_id}/evaluations/compare")
    def compare_evaluations(project_id: str, baseline: str, candidate: str):
        return evaluation.compare(state, project_id, baseline, candidate)


_PRIVATE_RESEARCH_ERROR = "Private research URLs over HTTP require explicit server opt-in"


def require_public_research(binding: dict, *, allow_private: bool = False) -> None:
    if allow_private or binding.get("allow_private"):
        raise ValueError(_PRIVATE_RESEARCH_ERROR)
    try:
        tools.public_research_addresses(binding)
    except ValueError:
        raise ValueError(_PRIVATE_RESEARCH_ERROR) from None


def probe_project_tools(state: State, project: dict, timeout: int, *, allow_private_research: bool) -> dict:
    if not allow_private_research:
        binding = catalog.resolve_binding(project, "research")["binding"]
        if binding.get("allow_private"):
            raise ValueError(_PRIVATE_RESEARCH_ERROR)
        if binding.get("tool") != "search-endpoint":
            require_public_research(binding)
    try:
        return tools.doctor(state, project, probe=True, timeout=timeout, allow_private_research=allow_private_research)
    except tools.PublicResearchError:
        raise ValueError(_PRIVATE_RESEARCH_ERROR) from None


def _register_research_routes(router: APIRouter, state: State, *, allow_private_research: bool) -> None:
    @router.post("/api/projects/{project_id}/research-runs")
    def observe_sources(project_id: str, body: ResearchPayload):
        options = research.ObservationOptions(body.max_bytes, body.timeout, body.allow_private, body.id)
        if allow_private_research:
            return research.run(state, project_id, body.urls, options)
        binding = catalog.resolve_binding(state.project(project_id), "research")["binding"]
        require_public_research(binding, allow_private=body.allow_private)
        return research.run(state, project_id, body.urls, options, public_binding=binding)

    @router.post("/api/projects/{project_id}/research-runs/{run_id}/cancel")
    def cancel_research(project_id: str, run_id: str):
        return research.cancel(state, project_id, run_id)

    @router.get("/api/projects/{project_id}/research-proposals/{proposal_id}")
    def source_proposal(project_id: str, proposal_id: str):
        return research.proposal(state, project_id, proposal_id)

    @router.post("/api/projects/{project_id}/research-proposals/{proposal_id}/review")
    def review_source(project_id: str, proposal_id: str, body: ReviewPayload):
        return research.review(state, project_id, proposal_id, research.ReviewDecision(body.status, body.revision, body.reason))


def build_improvement_router(state: State, *, allow_private_research: bool) -> APIRouter:
    router = APIRouter()
    _register_retrospective_inputs_routes(router, state)
    _register_retrospective_results_routes(router, state)
    _register_document_correction_routes(router, state)
    _register_memory_routes(router, state)
    _register_skill_routes(router, state)
    _register_evaluation_routes(router, state)
    _register_research_routes(router, state, allow_private_research=allow_private_research)
    return router
