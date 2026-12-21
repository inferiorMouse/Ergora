"""HTTP routes for Autopilot profiles, DAG runs, checkpoint decisions, and Supervisor chat."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field, field_validator

from ergora.autopilot import supervisor
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.interfaces.http.http_models import Payload
from ergora.operations import rsi_observability
from ergora.review import ledger, packets
from ergora.storage.state import State


class AutopilotPayload(Payload):
    model_config = ConfigDict(extra="forbid", strict=True)


class SaveProfilePayload(AutopilotPayload):
    name: str = Field(min_length=1, max_length=64)
    content: str | None = Field(default=None, max_length=profiles.MAX_CONFIG_BYTES)
    format: Literal["yaml", "yml", "toml", "json"] = "yaml"
    config: dict[str, Any] | None = None
    overwrite: bool = True


class StartRunPayload(AutopilotPayload):
    profile: str | None = Field(default=None, min_length=1, max_length=64)
    config: dict[str, Any] | None = None
    content: str | None = Field(default=None, max_length=profiles.MAX_CONFIG_BYTES)
    format: Literal["yaml", "yml", "toml", "json"] = "yaml"
    goal: str | None = Field(default=None, max_length=16_384)
    mode: Literal["text-only", "task-mcp"] | None = None
    inactivity_timeout_seconds: int | None = Field(default=None, ge=1, le=86_400)
    max_concurrency: int | None = Field(default=None, ge=profiles.MIN_MAX_CONCURRENCY, le=profiles.MAX_MAX_CONCURRENCY)
    project_skills: bool | None = None
    swap_review_models: bool | None = None
    prior_review: str | None = None
    review_tier: Literal["auto", "small", "full"] | None = None
    triage_prepass: Literal["auto", "on", "off"] | None = None
    re_review_mode: Literal["auto", "targeted", "full"] | None = None
    review_packet: dict[str, Any] | None = None
    leaf_skills: dict[str, str | list[str]] | None = None
    human_gates: list[str] = Field(default_factory=list, max_length=128)
    auto_accept: bool | None = None
    wall_seconds: int | None = Field(default=None, ge=10, le=86_400)
    max_rounds: int | None = Field(default=None, ge=1, le=20)
    checkpoint_ttl_seconds: int | None = Field(default=None, ge=1, le=604_800)
    allowed_tools: list[str] = Field(default_factory=list, max_length=128)
    owner_receipts: bool = False
    advance: bool = False


class AdvanceRunPayload(AutopilotPayload):
    retry_failed: bool = False


class DecideRunPayload(AutopilotPayload):
    action: str = Field(json_schema_extra={"enum": list(engine.DECISION_ACTIONS)})
    decision_id: str = Field(min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=16_384)
    carryover_blockers: list[str] | None = None
    wall_seconds: int | None = Field(default=None, ge=10, le=86_400)
    max_rounds: int | None = Field(default=None, ge=1, le=20)
    to_round: int | None = None
    fallback_backend: str | None = Field(default=None, min_length=1, max_length=64)
    fallback_model: str | None = Field(default=None, min_length=1, max_length=256)
    finding_adjudications: list[dict[str, Any]] | None = Field(default=None, min_length=1, max_length=ledger.MAX_ADJUDICATIONS)
    slice_budget_waiver: str | None = Field(default=None, min_length=1, max_length=4096)
    advance: bool = False

    @field_validator("action")
    @classmethod
    def validate_action(cls, value: str) -> str:
        if value not in engine.DECISION_ACTIONS:
            raise ValueError("Unknown decision action")
        return value

    @field_validator("finding_adjudications")
    @classmethod
    def validate_selectors(cls, value: list[dict] | None) -> list[dict] | None:
        return list(ledger.adjudication_selectors(value)) if value is not None else None


class CheckpointPayload(AutopilotPayload):
    node: str = Field(min_length=1, max_length=256)
    mode: Literal["auto", "human"]
    when: Literal["before", "after", "both"] | None = None


class StopRunPayload(AutopilotPayload):
    reason: str | None = Field(default=None, max_length=2048)


class SupervisorChatPayload(AutopilotPayload):
    message: str = Field(min_length=1, max_length=supervisor.MAX_MESSAGE_CHARS)
    session_id: str | None = Field(default=None, min_length=1, max_length=64)
    profile: str | None = Field(default=None, min_length=1, max_length=64)
    run_id: str | None = Field(default=None, min_length=1, max_length=64)
    project: str | None = Field(default=None, min_length=1, max_length=128)


def _map_value_error(error: ValueError) -> JSONResponse:
    message = str(error)
    if isinstance(error, engine.AutopilotNotFoundError):
        return JSONResponse({"error": message}, status_code=404)
    if isinstance(error, engine.AutopilotConflictError | engine.AdvanceInProgress):
        return JSONResponse({"error": message}, status_code=409)
    return JSONResponse({"error": message}, status_code=400)


def _run_route(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except ValueError as error:
        return _map_value_error(error)


def _parse_inline_content(content: str, fmt: str) -> dict[str, Any]:
    raw_bytes = content.encode("utf-8")
    if len(raw_bytes) > profiles.MAX_CONFIG_BYTES:
        raise ValueError(f"Autopilot config exceeds {profiles.MAX_CONFIG_BYTES} byte limit")
    return profiles.config_document(raw_bytes, f".{fmt}")


def _run_payload(state: State, run: dict[str, Any], *, event_limit: int = 100) -> dict[str, Any]:
    return {
        **run,
        **(engine.summarize_review_outcome(run) if run.get("acceptance_report") else {}),
        "events": engine.read_recent_run_events(state, str(run["run_id"]), limit=event_limit),
    }


def _profile_payload(record: dict[str, Any]) -> dict[str, Any]:
    return {
        **record,
        "yaml": profiles.export_profile_yaml(record),
    }


def _save_profile_action(state: State, body: SaveProfilePayload) -> dict[str, Any]:
    if (body.content is None) == (body.config is None):
        raise ValueError("Provide exactly one of 'content' or 'config'")
    safe_name = profiles.validate_profile_name(body.name)
    raw_config = _parse_inline_content(body.content, body.format) if body.content is not None else body.config
    if raw_config is None:
        raise ValueError("Profile request requires either inline content or config mapping")
    saved = profiles.save_profile(state, safe_name, raw_config, overwrite=body.overwrite)
    return _profile_payload(saved)


def _start_run_action(state: State, body: StartRunPayload) -> dict[str, Any]:
    sources = sum(item is not None for item in (body.profile, body.config, body.content))
    if sources != 1:
        raise ValueError("Provide exactly one of 'profile', 'config', or 'content'")
    profile_name: str | None = None
    raw_config: dict[str, Any] | None = None
    if body.profile is not None:
        profile_name = profiles.validate_profile_name(body.profile)
    elif body.content is not None:
        raw_config = _parse_inline_content(body.content, body.format)
    else:
        raw_config = body.config
    overrides = body.model_dump(exclude_unset=True, exclude={"profile", "config", "content", "format", "advance", "review_packet"})
    with ExitStack() as staging:
        if body.review_packet is not None:
            # HTTP accepts packet content only. The same packet reader and candidate checks run at admission.
            directory = Path(staging.enter_context(TemporaryDirectory(dir=state.root.resolve())))
            (directory / "packet.json").write_bytes(packets.encode(body.review_packet))
            overrides["review_packet"] = directory
        options = engine.bind_start_options(overrides, auto_advance=body.advance)
        run = engine.start_run(state, profile_name=profile_name, raw_config=raw_config, options=options)
    return _run_payload(state, run)


def _chat_action(state: State, body: SupervisorChatPayload) -> dict[str, Any]:
    if not body.message.strip():
        raise ValueError("Supervisor message must be non-empty")
    session = supervisor.open_session(
        state,
        supervisor.OpenSessionOptions(
            session_id=body.session_id,
            profile_name=body.profile,
            run_id=body.run_id,
            project=body.project,
        ),
    )
    session_id = str(session["session_id"])
    turn = supervisor.handle_message(state, session_id, body.message)
    latest = supervisor.load_session(state, session_id)
    return {
        **turn,
        "project": latest.get("project"),
        "transcript": latest.get("transcript", []),
    }


def _register_profile_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/autopilot/profiles")
    def list_autopilot_profiles():
        return _run_route(lambda: {"schema_version": 1, "profiles": profiles.list_profiles(state)})

    @router.get("/api/autopilot/profiles/{name}")
    def get_autopilot_profile(name: str):
        return _run_route(lambda: _profile_payload(profiles.load_profile(state, name)))

    @router.post("/api/autopilot/profiles")
    def save_autopilot_profile(body: SaveProfilePayload):
        return _run_route(lambda: _save_profile_action(state, body))

    @router.delete("/api/autopilot/profiles/{name}")
    def delete_autopilot_profile(name: str):
        return _run_route(lambda: profiles.delete_profile(state, name))


def _register_run_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/autopilot/runs")
    def list_autopilot_runs(project: str | None = None, status: str | None = None):
        def _action() -> dict[str, Any]:
            runs = engine.list_runs(state, project_id=project)
            if status is not None:
                runs = [item for item in runs if item.get("status") == status]
            return {"schema_version": 1, "runs": runs}

        return _run_route(_action)

    @router.get("/api/autopilot/runs/{run_id}")
    def get_autopilot_run(
        run_id: str,
        event_limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ):
        return _run_route(lambda: _run_payload(state, engine.inspect_run(state, run_id), event_limit=event_limit))

    @router.get("/api/autopilot/runs/{run_id}/trajectory")
    def get_autopilot_run_trajectory(run_id: str):
        return _run_route(lambda: rsi_observability.run_trajectory(state, run_id))

    @router.get("/api/autopilot/trajectories")
    def list_autopilot_trajectories(
        project: str | None = None,
        workflow: str | None = None,
        window: Annotated[int, Query(ge=1, le=1000)] = 50,
    ):
        return _run_route(
            lambda: rsi_observability.trajectory_view(
                state,
                project=project,
                workflow=workflow,
                window_runs=window,
            )
        )

    @router.post("/api/autopilot/runs")
    def create_autopilot_run(body: StartRunPayload):
        return _run_route(lambda: _start_run_action(state, body))

    @router.post("/api/autopilot/runs/{run_id}/advance")
    def advance_autopilot_run(run_id: str, body: AdvanceRunPayload | None = None):
        advance = engine.retry_failed_run if body and body.retry_failed else engine.advance_run
        return _run_route(lambda: _run_payload(state, advance(state, run_id)))

    @router.post("/api/autopilot/runs/{run_id}/decide")
    def decide_autopilot_run(run_id: str, body: DecideRunPayload):
        return _run_route(
            lambda: _run_payload(
                state,
                engine.decide_run(
                    state,
                    run_id,
                    body.action,
                    engine.DecisionOptions(
                        note=body.note,
                        expected_decision_id=body.decision_id,
                        auto_advance=body.advance,
                        wall_seconds=body.wall_seconds,
                        max_rounds=body.max_rounds,
                        to_round=body.to_round,
                        fallback_backend=body.fallback_backend,
                        fallback_model=body.fallback_model,
                        finding_adjudications=body.finding_adjudications,
                        slice_budget_waiver=body.slice_budget_waiver,
                    ),
                    carryover_blockers=body.carryover_blockers,
                ),
            )
        )

    @router.post("/api/autopilot/runs/{run_id}/checkpoint")
    def update_autopilot_checkpoint(run_id: str, body: CheckpointPayload):
        return _run_route(
            lambda: _run_payload(
                state,
                engine.set_checkpoint(
                    state,
                    run_id,
                    body.node,
                    mode=body.mode,
                    options=engine.CheckpointOptions(when=body.when),
                ),
            )
        )

    @router.post("/api/autopilot/runs/{run_id}/stop")
    def stop_autopilot_run(run_id: str, body: StopRunPayload | None = None):
        reason = body.reason if body is not None else None
        return _run_route(lambda: _run_payload(state, engine.stop_run(state, run_id, reason=reason)))


def _register_supervisor_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/autopilot/sessions")
    def list_autopilot_sessions(project: str | None = None):
        def _action() -> dict[str, Any]:
            sessions = supervisor.list_sessions(state)
            if project is not None:
                sessions = [item for item in sessions if item.get("project") == project]
            return {"schema_version": 1, "sessions": sessions}

        return _run_route(_action)

    @router.get("/api/autopilot/sessions/{session_id}")
    def get_autopilot_session(session_id: str):
        return _run_route(lambda: supervisor.load_session(state, session_id))

    @router.post("/api/autopilot/chat")
    def autopilot_supervisor_chat(body: SupervisorChatPayload):
        return _run_route(lambda: _chat_action(state, body))


def build_autopilot_router(state: State) -> APIRouter:
    """Build local control-plane routes for Autopilot profiles, runs, checkpoints, and Supervisor chat."""
    router = APIRouter()
    _register_profile_routes(router, state)
    _register_run_routes(router, state)
    _register_supervisor_routes(router, state)
    return router
