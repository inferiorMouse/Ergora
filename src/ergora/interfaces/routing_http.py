"""HTTP routes for multi-agent role routing profiles, previews, and atomic switching."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import Field

import ergora.agents.backends as agent_backends
import ergora.configuration.routing as routing
from ergora.interfaces.http_models import Payload
from ergora.storage.state import State


class RoleBindingsPreviewPayload(Payload):
    revision: int = Field(strict=True, ge=1)
    profile: str | None = None
    template: str | None = None
    bindings: dict[str, dict[str, Any]] | None = None
    tool_models: dict[str, str] | None = None
    tool_efforts: dict[str, str] | None = None


class RoleBindingsApplyPayload(Payload):
    revision: int = Field(strict=True, ge=1)
    bindings: dict[str, dict[str, Any]]
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def enriched_routing_profiles() -> dict[str, Any]:
    """Return built-in routing profiles and model catalog enriched with verified backend modes."""
    payload = routing.routing_profiles()
    agent_backends.enrich_model_catalog(payload["model_catalog"])
    return payload


def build_routing_router(state: State) -> APIRouter:
    router = APIRouter()

    @router.get("/api/routing-profiles")
    def get_routing_profiles():
        return enriched_routing_profiles()

    @router.get("/api/projects/{project_id}/role-bindings")
    def get_project_role_bindings(project_id: str, template: str | None = None):
        matrix = routing.role_matrix(state, project_id, template=template)
        agent_backends.enrich_model_catalog(matrix["model_catalog"])
        return matrix

    @router.post("/api/projects/{project_id}/role-bindings/preview")
    def preview_project_role_bindings(project_id: str, body: RoleBindingsPreviewPayload):
        return routing.preview_role_bindings(
            state,
            project_id,
            routing.RoleSwitchRequest(
                expected_revision=body.revision,
                profile=body.profile,
                template=body.template,
                bindings=body.bindings,
                tool_models=body.tool_models,
                tool_efforts=body.tool_efforts,
            ),
        )

    @router.put("/api/projects/{project_id}/role-bindings")
    def apply_project_role_bindings(project_id: str, body: RoleBindingsApplyPayload):
        return routing.apply_role_bindings(
            state,
            project_id,
            expected_revision=body.revision,
            bindings=body.bindings,
            preview_sha256=body.preview_sha256,
        )

    return router
