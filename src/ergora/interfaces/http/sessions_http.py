"""Agent runs, sessions, composition inputs, and kernel HTTP routes."""

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.runs as agent_runs
import ergora.improvement.kernel as kernel
from ergora.agents import run_inspection
from ergora.agents.attempts import run_admission
from ergora.agents.sessions import continuations, session_dispatch, session_records
from ergora.interfaces.http.http_models import Payload
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.storage.state import State


class CompositionInputPayload(Payload):
    directory: str
    input_digest: str
    mode: Literal["text-only", "task-mcp"] | None = None
    backend: str | None = None
    model: str | None = None
    effort: str | None = None
    reason: str | None = None
    codex_config: str | None = None

    def arguments(self) -> dict:
        values = self.model_dump()
        values['source'] = Path(values.pop('directory'))
        if values['codex_config'] is not None:
            values['codex_config'] = Path(values['codex_config'])
        return values


class CompositionRunPayload(CompositionInputPayload):
    timeout: int | None = Field(default=None, strict=True, ge=1, le=MAX_AGENT_WALL_SECONDS)
    inactivity_timeout: int | None = Field(default=None, strict=True, ge=1, le=MAX_AGENT_WALL_SECONDS)


class AgentPayload(Payload):
    role: str
    effort: str | None = None
    prompt: str
    timeout: int = Field(default=300, strict=True, ge=1, le=MAX_AGENT_WALL_SECONDS)
    skills: list[str] = Field(default_factory=list)
    recall: str | None = None
    template: str | None = None
    session_intent: str | None = None
    expected_revision: int | None = Field(default=None, strict=True, ge=1)
    codex_config: str | None = None


class AgentContinuePayload(Payload):
    parent_run_id: str
    prompt: str
    expected_revision: int = Field(strict=True, ge=1)
    intent_id: str
    timeout: int = Field(default=300, strict=True, ge=1, le=MAX_AGENT_WALL_SECONDS)


class AgentStopPayload(Payload):
    run_id: str
    intent_id: str


class KernelPayload(Payload):
    action: str = "plan"
    timeout: int = Field(default=30, strict=True)
    reconcile_reason: str | None = None


def _register_agent_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/agent-runs")
    def agent_run(project_id: str, body: AgentPayload):
        return agent_runs.run_agent(state, project_id, body.role, body.prompt, body.timeout, body.skills, body.recall, body.template,
                                    effort=body.effort, session_intent=body.session_intent, expected_revision=body.expected_revision,
                                    codex_config=Path(body.codex_config) if body.codex_config is not None else None)

    @router.get("/api/projects/{project_id}/agent-runs")
    def list_agent_runs(project_id: str):
        return run_inspection.runs(state, project_id)

    @router.get("/api/projects/{project_id}/agent-sessions")
    def list_agent_sessions(project_id: str, after: Annotated[int, Query(ge=0)] = 0,
                            limit: Annotated[int, Query(ge=1, le=100)] = 20, intent_id: str | None = None):
        return session_records.sessions(state, project_id, after=after, limit=limit, intent_id=intent_id)

    @router.get("/api/projects/{project_id}/agent-sessions/{session_id}")
    def inspect_agent_session(project_id: str, session_id: str, after: Annotated[int, Query(ge=0)] = 0,
                              limit: Annotated[int, Query(ge=1, le=100)] = 20):
        return session_records.inspect_session(state, project_id, session_id, after=after, limit=limit)

    @router.get("/api/projects/{project_id}/agent-sessions/{session_id}/continuations/{intent_id}")
    def inspect_agent_continuation(project_id: str, session_id: str, intent_id: str, parent_run_id: str):
        return continuations.continuation_receipt(state, project_id, session_id, parent_run_id, intent_id)

    @router.post("/api/projects/{project_id}/agent-sessions/{session_id}/continue")
    def continue_agent_session(project_id: str, session_id: str, body: AgentContinuePayload):
        return session_dispatch.continue_session(state, project_id, session_id, body.parent_run_id, body.prompt,
                                           expected_revision=body.expected_revision, intent_id=body.intent_id, timeout=body.timeout)

    @router.post("/api/projects/{project_id}/agent-sessions/{session_id}/stop")
    def stop_agent_session(project_id: str, session_id: str, body: AgentStopPayload):
        return session_dispatch.stop_session(state, project_id, session_id, body.run_id, intent_id=body.intent_id)


def _register_composition_input_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/composition-inputs/check")
    def check_composition_input(project_id: str, body: CompositionInputPayload):
        arguments = body.arguments()
        admission = run_admission.check_input(state, project_id, **arguments)
        return agent_backends.attach_inference_routing(admission, mode=admission["policy"]["mode"], codex_config=arguments["codex_config"])

    @router.post("/api/projects/{project_id}/composition-inputs/run")
    def run_composition_input(project_id: str, body: CompositionRunPayload):
        return agent_runs.run_input(state, project_id, **body.arguments())


def _register_kernel_routes(router: APIRouter, state: State) -> None:
    @router.post("/api/projects/{project_id}/kernel-runs")
    def kernel_create(project_id: str, body: KernelPayload):
        return kernel.create(state, project_id, body.action, body.timeout)

    @router.post("/api/projects/{project_id}/kernel-runs/{run_id}")
    def kernel_operate(project_id: str, run_id: str, body: KernelPayload):
        return kernel.operate(state, project_id, run_id, body.action, body.timeout, body.reconcile_reason)


class _HistoryQuery(BaseModel):
    native_history: bool = False
    history_offset: int = 0
    history_limit: int = 65536
    history_revision: str | None = None


def _register_output_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/projects/{project_id}/agent-runs/{run_id}/output")
    def agent_output(project_id: str, run_id: str, query: Annotated[_HistoryQuery, Query()]):
        return run_inspection.output(state, project_id, run_id, native_history=query.native_history,
                                     offset=query.history_offset, limit=query.history_limit, revision=query.history_revision)


def build_sessions_router(state: State) -> APIRouter:
    router = APIRouter()
    _register_agent_routes(router, state)
    _register_composition_input_routes(router, state)
    _register_kernel_routes(router, state)
    _register_output_routes(router, state)
    return router
