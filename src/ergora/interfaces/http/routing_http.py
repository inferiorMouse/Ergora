"""HTTP routes for multi-agent role routing matrix, previews, and atomic switching."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import Field

import ergora.agents.backend_adapters.registry as agent_backends
import ergora.configuration.routing as routing
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.interfaces.http.http_models import Payload
from ergora.storage.state import State


class RoleBindingsPreviewPayload(Payload):
    revision: int = Field(strict=True, ge=1)
    template: str | None = None
    preset: str | None = None
    bindings: dict[str, dict[str, Any]] | None = None
    tool_models: dict[str, str] | None = None
    tool_efforts: dict[str, str] | None = None


class RoleBindingsApplyPayload(Payload):
    preset: str | None = None
    revision: int = Field(strict=True, ge=1)
    bindings: dict[str, dict[str, Any]]
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def enriched_model_catalog() -> dict[str, dict[str, Any]]:
    """Return the backend model catalog enriched with verified backend modes."""
    catalog = routing.model_catalog()
    agent_backends.enrich_model_catalog(catalog)
    return catalog


def build_routing_router(state: State) -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects/{project_id}/role-bindings")
    def get_project_role_bindings(project_id: str, template: str | None = None, preset: str | None = None):
        matrix = routing.role_matrix(state, project_id, template=template, allowed_roles=workflows.preset_roles(preset))
        if preset is not None:
            matrix["preset"] = preset
        agent_backends.enrich_model_catalog(matrix["model_catalog"])
        return matrix

    @router.post("/api/projects/{project_id}/role-bindings/preview")
    def preview_project_role_bindings(project_id: str, body: RoleBindingsPreviewPayload):
        preview = routing.preview_role_bindings(
            state,
            project_id,
            routing.RoleSwitchRequest(
                expected_revision=body.revision,
                template=body.template,
                allowed_roles=workflows.preset_roles(body.preset),
                bindings=body.bindings,
                tool_models=body.tool_models,
                tool_efforts=body.tool_efforts,
            ),
        )

        if body.preset is not None:
            preview["preset"] = body.preset
        return preview

    @router.put("/api/projects/{project_id}/role-bindings")
    def apply_project_role_bindings(project_id: str, body: RoleBindingsApplyPayload):
        if body.preset is not None:
            routing.preview_role_bindings(state, project_id, routing.RoleSwitchRequest(
                expected_revision=body.revision, bindings=body.bindings, allowed_roles=workflows.preset_roles(body.preset),
            ))
        return projects.project_output(routing.apply_role_bindings(
            state,
            project_id,
            expected_revision=body.revision,
            bindings=body.bindings,
            preview_sha256=body.preview_sha256,
        ))

    return router
