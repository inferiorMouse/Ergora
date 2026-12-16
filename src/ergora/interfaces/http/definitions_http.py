"""Agent definition, workflow definition, and composition HTTP routes."""

from pathlib import Path
from typing import Literal

from fastapi import APIRouter
from pydantic import Field

import ergora.definitions.agents as agent_definitions
import ergora.definitions.bundles as definition_bundles
import ergora.definitions.workflows as workflow_definitions
from ergora.interfaces.http.http_models import Payload
from ergora.storage.state import State


class DefinitionImportPayload(Payload):
    directory: str


class DefinitionRevisionPayload(Payload):
    base_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    definition: dict
    resource_changes: dict | None = None
    accepted_candidate: dict | None = None


class WorkflowRevisionCheckPayload(DefinitionRevisionPayload):
    impact: dict | None = None


class DefinitionFilePayload(Payload):
    base_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    path: str
    offset: int = Field(default=0, strict=True, ge=0)
    limit: int = Field(default=65_536, strict=True, ge=1, le=65_536)


class DefinitionDocumentPayload(Payload):
    text: str
    format: Literal["json", "yaml"] = "json"


class CompositionSelectionPayload(Payload):
    id: str
    version: str
    grant: dict


class CompositionPreviewPayload(CompositionSelectionPayload):
    admission: dict | None = None


class CompositionFreezePayload(CompositionSelectionPayload):
    preview_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


def _register_agent_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/agent-definitions")
    def agent_library(role: str | None = None, specialty: str | None = None):
        return agent_definitions.definitions(state, role=role, specialty=specialty)

    @router.post("/api/definition-documents/convert")
    def convert_definition_document(body: DefinitionDocumentPayload):
        return definition_bundles.convert_document(body.text, body.format)

    @router.get("/api/agent-definitions/{identity}/{version}")
    def agent_definition(identity: str, version: str):
        return agent_definitions.get(state, identity, version, material=True)

    @router.post("/api/agent-definitions/{identity}/{version}/revisions/check")
    def check_agent_revision(identity: str, version: str, body: DefinitionRevisionPayload):
        return agent_definitions.revise(state, identity, version, **body.model_dump())

    @router.post("/api/agent-definitions/{identity}/{version}/revisions")
    def publish_agent_revision(identity: str, version: str, body: DefinitionRevisionPayload):
        return agent_definitions.revise(state, identity, version, **body.model_dump(), publish=True)

    @router.post("/api/agent-definitions/{identity}/{version}/revisions/preview-resources")
    def preview_agent_resources(identity: str, version: str, body: DefinitionRevisionPayload):
        return agent_definitions.revise(state, identity, version, **body.model_dump(), preview_resources=True)

    @router.post("/api/agent-definitions/{identity}/{version}/files/read")
    def read_agent_file(identity: str, version: str, body: DefinitionFilePayload):
        return agent_definitions.read_file(state, identity, version, **body.model_dump())


def _register_workflow_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/workflow-definitions")
    def workflow_library():
        return workflow_definitions.definitions(state)

    @router.post("/api/workflow-definitions/import")
    def import_workflow_definition(body: DefinitionImportPayload):
        return workflow_definitions.import_bundle(state, Path(body.directory))

    @router.get("/api/workflow-definitions/{identity}/{version}")
    def workflow_definition(identity: str, version: str):
        return workflow_definitions.get(state, identity, version, material=True)

    @router.post("/api/workflow-definitions/{identity}/{version}/revisions/check")
    def check_workflow_revision(identity: str, version: str, body: WorkflowRevisionCheckPayload):
        return workflow_definitions.revise(state, identity, version, **body.model_dump())

    @router.post("/api/workflow-definitions/{identity}/{version}/revisions")
    def publish_workflow_revision(identity: str, version: str, body: DefinitionRevisionPayload):
        return workflow_definitions.revise(state, identity, version, **body.model_dump(), publish=True)

    @router.post("/api/workflow-definitions/{identity}/{version}/revisions/preview-resources")
    def preview_workflow_resources(identity: str, version: str, body: WorkflowRevisionCheckPayload):
        return workflow_definitions.revise(state, identity, version, **body.model_dump(), preview_resources=True)

    @router.post("/api/workflow-definitions/{identity}/{version}/files/read")
    def read_workflow_file(identity: str, version: str, body: DefinitionFilePayload):
        return workflow_definitions.read_file(state, identity, version, **body.model_dump())


def _register_composition_routes(router: APIRouter, state: State) -> None:
    @router.get("/api/composition/presets")
    def composition_presets():
        return workflow_definitions.presets()

    @router.post("/api/composition/presets/{identity}/install")
    def install_composition_preset(identity: str):
        return workflow_definitions.install_preset(state, identity)

    @router.post("/api/composition/preview")
    def preview_composition(body: CompositionPreviewPayload):
        from ergora.interfaces.presentation import composition_preview

        return composition_preview.preview(state.root, body.id, body.version, body.grant, body.admission)

    @router.post("/api/composition/manifests")
    def freeze_composition(body: CompositionFreezePayload):
        return workflow_definitions.freeze_manifest(state.root, body.id, body.version, body.grant, body.preview_sha256)

    @router.get("/api/composition/manifests/{preview_sha256}")
    def frozen_composition(preview_sha256: str, material: bool = False):
        return workflow_definitions.frozen_manifest(state.root, preview_sha256, material=material)


def build_definitions_router(state: State) -> APIRouter:
    router = APIRouter()
    _register_agent_routes(router, state)
    _register_workflow_routes(router, state)
    _register_composition_routes(router, state)
    return router
