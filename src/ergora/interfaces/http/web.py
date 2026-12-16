"""Local control plane. All state transitions use the same application functions as the CLI."""

import hashlib
import hmac
import os
import secrets
import sys
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import ergora.configuration.projects as projects
import ergora.configuration.registrations as registrations
import ergora.definitions.skills as skill_assets
import ergora.improvement.evaluation as evaluation
import ergora.improvement.kernel as kernel
import ergora.improvement.memory as memory
import ergora.improvement.research as research
import ergora.issues.application as issues
import ergora.issues.writebacks as issue_writebacks
import ergora.operations.services as services
import ergora.operations.tools as tools
from ergora import __version__
from ergora._paths import DATA_ROOT
from ergora.agents import run_inspection
from ergora.agents.sessions import session_records
from ergora.configuration import catalog as components
from ergora.configuration import role_contracts
from ergora.evidence.agent_sources import RunNotFound
from ergora.interfaces.http.autopilot_http import build_autopilot_router
from ergora.interfaces.http.definitions_http import build_definitions_router
from ergora.interfaces.http.http_models import Payload, RevisionPayload
from ergora.interfaces.http.improvement_http import (
    build_improvement_router,
    probe_project_tools,
    require_public_research,
)
from ergora.interfaces.http.routing_http import build_routing_router, enriched_model_catalog
from ergora.interfaces.http.sessions_http import build_sessions_router
from ergora.interfaces.presentation.brand import brand_payload
from ergora.interfaces.presentation.keybindings import keybindings_payload
from ergora.storage.assets import write_atomic_text
from ergora.storage.state import State


def build_ui_router(state: State) -> APIRouter:
    """Build read-only UI metadata routes consumed by the Obsidian Dark Web console."""
    router = APIRouter()

    @router.get("/api/ui/brand")
    def ui_brand():
        return brand_payload()

    @router.get("/api/ui/keybindings")
    def ui_keybindings():
        return keybindings_payload(state.root)

    return router


class ProjectPayload(Payload):
    id: str
    repo: str


class BindingPayload(RevisionPayload):
    binding: dict


class CorrectionSuggestionsPayload(Payload):
    enabled: bool = Field(strict=True)
    revision: int = Field(strict=True, ge=1)


class DoctorPayload(Payload):
    timeout: int = Field(default=5, strict=True, ge=1, le=30)


class ServicesPayload(Payload):
    action: Literal["start", "stop", "shutdown"]
    names: list[str] = Field(default_factory=list)
    revision: int = Field(strict=True, ge=1)
    confirm: bool = Field(default=False, strict=True)
    timeout: int = Field(default=30, strict=True, ge=1, le=60)


class RegistrationPayload(Payload):
    definition: dict
    revision: int = Field(strict=True, ge=0)


class RegistrationRevisionPayload(Payload):
    revision: int = Field(strict=True, ge=0)


class RegistrationImportPayload(RegistrationPayload):
    preview_sha256: str = Field(pattern="^[0-9a-f]{64}$")


class IssueCapturePayload(Payload):
    revision: int = Field(strict=True, ge=1)


class IssueLinkPayload(IssueCapturePayload):
    snapshot_sha256: str
    task_id: str
    creation_sha256: str
    reason: str


class IssueWritebackPreparePayload(IssueCapturePayload):
    task_id: str
    run_id: str
    candidate_sha: str


class IssueLabelPreparePayload(IssueWritebackPreparePayload):
    label_name: str = Field(min_length=1)


class IssueCandidateObservePayload(IssueWritebackPreparePayload):
    base_branch: str


class IssueReviewLinkPayload(IssueCandidateObservePayload):
    review_number: str
    reason: str


class IssueWritebackSendPayload(IssueCapturePayload):
    confirm: bool = Field(strict=True)


class IssueWritebackObservePayload(Payload):
    comment_id: str | None = None
    page: int = Field(default=1, strict=True, ge=1, le=10_000)
    cursor: str | None = None


_MAX_REQUEST_BYTES = 4_000_000


def prepare_serve_token(home: Path | None = None) -> tuple[str, Path]:
    """Generate and persist a 0600 per-server loopback bearer token under the state root."""
    state = State(home)
    token = secrets.token_urlsafe(32)
    path = state.root / ".web-token"
    write_atomic_text(path, token + "\n", mode=0o600)
    return token, path


def _authorized(request: Request, auth_token: str, session_cookie: str) -> bool:
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer ") and hmac.compare_digest(header[7:], auth_token):
        return True
    cookie = request.cookies.get(session_cookie)
    return cookie is not None and hmac.compare_digest(cookie, auth_token)


def _apply_security_headers(response):
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    return response


def create_app(home: Path | None = None, *, auth_token: str | None = None,
               allow_private_research: bool = False) -> FastAPI:
    if auth_token is not None and not auth_token.strip():
        raise ValueError("Local authentication token must be non-empty")
    state = State(home)
    # A browser shares cookies across ports on the same host.
    session_cookie = "ergora_session_" + hashlib.sha256(os.fsencode(state.root)).hexdigest()[:16]
    application = FastAPI(title="Ergora", version=__version__, docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @application.middleware("http")
    async def local_boundary(request: Request, call_next):
        if auth_token is not None:
            if request.url.path == "/" and request.method == "GET" and "token" in request.query_params:
                candidate = request.query_params["token"]
                if not hmac.compare_digest(candidate, auth_token):
                    return _apply_security_headers(JSONResponse({"error": "Invalid local authentication token"}, status_code=401))
                redirect = RedirectResponse(url="/", status_code=302)
                redirect.set_cookie(session_cookie, auth_token, httponly=True, samesite="strict", path="/")
                return _apply_security_headers(redirect)
            if ((request.url.path == "/" or request.url.path.startswith("/api/"))
                    and not _authorized(request, auth_token, session_cookie)):
                return _apply_security_headers(JSONResponse({"error": "Local authentication token required"}, status_code=401))
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin is not None and origin != expected):
                return _apply_security_headers(JSONResponse({"error": "Use the local console origin"}, status_code=403))
            if request.method in ("POST", "PUT", "DELETE", "PATCH"):
                if request.headers.get("x-ergora-request") != "1":
                    return _apply_security_headers(JSONResponse({"error": "Missing local request header"}, status_code=403))
                raw_length = request.headers.get("content-length")
                if raw_length is not None:
                    try:
                        declared = int(raw_length)
                    except ValueError:
                        return _apply_security_headers(JSONResponse({"error": "Invalid Content-Length header"}, status_code=400))
                    if declared < 0 or declared > _MAX_REQUEST_BYTES:
                        return _apply_security_headers(JSONResponse({"error": "Request exceeds 4 MB"}, status_code=413))
                chunks: list[bytes] = []
                total = 0
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > _MAX_REQUEST_BYTES:
                        return _apply_security_headers(JSONResponse({"error": "Request exceeds 4 MB"}, status_code=413))
                    chunks.append(chunk)
                request._body = b"".join(chunks)
        response = await call_next(request)
        return _apply_security_headers(response)

    @application.exception_handler(session_records.SessionRejected)
    async def session_admission_rejected(request, error):
        return JSONResponse(status_code=400, content={"error": str(error), "admission_rejected": True,
                            "native_effect_started": False, "intent_id": error.intent_id})

    @application.exception_handler(ValueError)
    async def application_error(request, error):
        status = 404 if isinstance(error, RunNotFound) else 400
        return JSONResponse({"error": str(error)}, status_code=status)

    @application.exception_handler(OSError)
    async def filesystem_error(request, error):
        if isinstance(error, FileNotFoundError):
            return JSONResponse({"error": "Requested local resource not found"}, status_code=400)
        if isinstance(error, BlockingIOError):
            return JSONResponse({"error": "Requested local resource is busy; retry shortly"}, status_code=409)
        if isinstance(error, PermissionError):
            return JSONResponse({"error": "Local filesystem permission denied"}, status_code=403)
        return JSONResponse({"error": "Local I/O operation failed"}, status_code=500)

    console = DATA_ROOT / "console"
    application.mount("/assets", StaticFiles(directory=console), name="assets")

    @application.get("/")
    def index():
        return FileResponse(console / "index.html")

    @application.get("/api/bootstrap")
    def bootstrap():
        return {"version": __version__, "projects": projects.project_output(projects.list_projects(state)), "tools": tools.catalog(),
                "layers": components.LAYERS,
                "templates": list(role_contracts.TEMPLATES),
                "agent_contracts": {kind: role_contracts.agent_contract(kind) for kind in role_contracts.TEMPLATES},
                "model_catalog": enriched_model_catalog(),
                "platform": sys.platform, "state_directory": str(state.root),
                "boundary": "local trusted-user control plane"}

    @application.get("/api/installation-profiles")
    def installation_profiles():
        return tools.installation_profiles()

    @application.post("/api/projects")
    def add_project(body: ProjectPayload):
        return projects.create(state, body.id, Path(body.repo))

    def check_registration(definition: dict) -> None:
        bindings = definition.get("bindings")
        if not allow_private_research and isinstance(bindings, dict) and isinstance(bindings.get("research"), dict):
            require_public_research(bindings["research"])

    @application.post("/api/project-registrations")
    def register_project(body: RegistrationPayload):
        check_registration(body.definition)
        return projects.project_output(registrations.register(state, body.definition, body.revision))

    @application.post("/api/project-registration-imports/preview")
    def preview_registration_import(body: RegistrationPayload):
        return projects.project_output(registrations.preview_import(state, body.definition, body.revision))

    @application.post("/api/project-registration-imports")
    def apply_registration_import(body: RegistrationImportPayload):
        check_registration(body.definition)
        return projects.project_output(registrations.apply_import(state, body.definition, body.revision, body.preview_sha256))

    @application.get("/api/projects/{project_id}/registration")
    def project_registration(project_id: str):
        return registrations.status(state, project_id)

    @application.post("/api/projects/{project_id}/registration/resume")
    def resume_registration(project_id: str, body: RegistrationRevisionPayload):
        return projects.project_output(registrations.resume(state, project_id, body.revision))

    @application.get("/api/projects/{project_id}/dashboard")
    def dashboard(project_id: str):
        project = state.project(project_id)
        return projects.project_output({
            "project": project, "configuration": projects.effective_configuration(project),
            "tools": tools.doctor(state, project),
            "agent_runs": run_inspection.runs(state, project_id), "memories": memory.records(state, project_id),
            "skills": skill_assets.versions(state, project_id), "evaluations": evaluation.listing(state, project_id),
            "research": research.listing(state, project_id),
            "kernel_runs": kernel.listing(state, project_id),
        })

    @application.get("/api/projects/{project_id}/configuration")
    def project_configuration(project_id: str):
        return projects.project_output(projects.effective_configuration(state.project(project_id)))

    @application.put("/api/projects/{project_id}/correction-suggestions")
    def set_correction_suggestions(project_id: str, body: CorrectionSuggestionsPayload):
        return projects.project_output(projects.set_correction_suggestions(state, project_id, body.enabled, body.revision))

    @application.post("/api/projects/{project_id}/doctor")
    def probe_tools(project_id: str, body: DoctorPayload):
        return probe_project_tools(state, state.project(project_id), body.timeout,
                                   allow_private_research=allow_private_research)

    @application.get("/api/projects/{project_id}/issues/{issue_id}")
    def project_issue(project_id: str, issue_id: str):
        return issues.show(state, project_id, issue_id)

    @application.post("/api/projects/{project_id}/issues/{issue_id}/snapshots")
    def capture_project_issue(project_id: str, issue_id: str, body: IssueCapturePayload):
        return issues.capture(state, project_id, issue_id, body.revision)

    @application.get("/api/projects/{project_id}/issue-snapshots")
    def saved_project_issues(project_id: str, limit: int = 50, after: str | None = None):
        return issues.snapshots(state, project_id, limit=limit, after=after)

    @application.get("/api/projects/{project_id}/issue-snapshots/{sha256}")
    def saved_project_issue(project_id: str, sha256: str):
        return issues.snapshot(state, project_id, sha256)

    @application.post("/api/projects/{project_id}/issue-links")
    def link_project_issue(project_id: str, body: IssueLinkPayload):
        return issues.link_task(state, project_id, body.snapshot_sha256, body.task_id,
                                body.creation_sha256, body.revision, body.reason)

    @application.get("/api/projects/{project_id}/issue-links")
    def project_issue_links(project_id: str, snapshot_sha256: str | None = None, task_id: str | None = None,
                            limit: int = 50, after: str | None = None):
        return issues.links(state, project_id, snapshot_sha256=snapshot_sha256, task_id=task_id,
                            limit=limit, after=after)

    @application.post("/api/projects/{project_id}/issue-writebacks")
    def prepare_issue_writeback(project_id: str, body: IssueWritebackPreparePayload):
        return issue_writebacks.prepare(state, project_id, body.task_id, body.revision,
                                        run_id=body.run_id, candidate_sha=body.candidate_sha)

    @application.post("/api/projects/{project_id}/issue-label-writebacks")
    def prepare_issue_label_writeback(project_id: str, body: IssueLabelPreparePayload):
        return issue_writebacks.prepare_label(state, project_id, body.task_id, body.revision,
                                              run_id=body.run_id, candidate_sha=body.candidate_sha,
                                              label_name=body.label_name)

    @application.post("/api/projects/{project_id}/candidate-observations")
    def observe_remote_candidate(project_id: str, body: IssueCandidateObservePayload):
        return issues.remote_candidate(state, project_id, body.task_id, body.revision,
                                       run_id=body.run_id, candidate_sha=body.candidate_sha,
                                       base_branch=body.base_branch)

    @application.post("/api/projects/{project_id}/candidate-review-links")
    def link_candidate_review(project_id: str, body: IssueReviewLinkPayload):
        return issues.link_review(state, project_id, body.task_id, body.revision,
                                  run_id=body.run_id, candidate_sha=body.candidate_sha, base_branch=body.base_branch,
                                  review_number=body.review_number, reason=body.reason)

    @application.get("/api/projects/{project_id}/candidate-review-links/{digest}")
    def saved_candidate_review(project_id: str, digest: str):
        return issues.review_link(state, project_id, digest)

    @application.get("/api/projects/{project_id}/issue-writebacks/{digest}")
    def saved_issue_writeback(project_id: str, digest: str):
        return issue_writebacks.status(state, project_id, digest)

    @application.post("/api/projects/{project_id}/issue-writebacks/{digest}/send")
    def send_issue_writeback(project_id: str, digest: str, body: IssueWritebackSendPayload):
        return issue_writebacks.send(state, project_id, digest, body.revision, confirm=body.confirm)

    @application.post("/api/projects/{project_id}/issue-writebacks/{digest}/observe")
    def observe_issue_writeback(project_id: str, digest: str, body: IssueWritebackObservePayload):
        return issue_writebacks.observe(state, project_id, digest,
                                        comment_id=body.comment_id, page=body.page, cursor=body.cursor)

    @application.get("/api/projects/{project_id}/services")
    def service_status(project_id: str):
        return services.status(state, project_id)

    @application.post("/api/projects/{project_id}/services")
    def control_services(project_id: str, body: ServicesPayload):
        return services.control(state, project_id, body.action, body.names, body.revision,
                                confirm=body.confirm, timeout=body.timeout)

    @application.get("/api/projects/{project_id}/services/{name}/logs")
    def service_logs(project_id: str, name: str, offset: int = 0, limit: int = 8192, stderr: bool = False):
        return services.logs(state, project_id, name, offset=offset, limit=limit, stderr=stderr)

    @application.put("/api/projects/{project_id}/bindings/{layer}")
    def bind(project_id: str, layer: str, body: BindingPayload):
        if layer == "research" and not allow_private_research:
            require_public_research(body.binding)
        return projects.project_output(projects.bind(state, project_id, layer, body.binding, body.revision))

    application.include_router(build_definitions_router(state))
    application.include_router(build_sessions_router(state))
    application.include_router(build_improvement_router(state, allow_private_research=allow_private_research))
    application.include_router(build_routing_router(state))
    application.include_router(build_ui_router(state))
    application.include_router(build_autopilot_router(state))

    return application
