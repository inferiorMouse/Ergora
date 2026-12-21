"""Prepare role input and validate composition permissions, backend binding and workspace."""

import json
import os
import shutil
from pathlib import Path
from typing import Any

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.mcp.scope as mcp_scope
import ergora.configuration.projects as projects
import ergora.configuration.routing as routing
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflow_definitions
from ergora.agents.attempts import run_delivery
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.configuration.bindings import validate_binding
from ergora.definitions.graph_contracts import (
    blind_permissions_forbidden,
    fact_rich_blind_permissions_forbidden,
    fixed_check_review,
    web_search_granted,
)
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.storage.assets import inventory_tree, is_link
from ergora.storage.state import State

_RECALL_HEADING = '\n\nProject observations with provenance (verify their applicability):\n'
_TEMPLATE_ROLE_HEADING = '\n\nTemplate role requirements (return exactly one matching JSON object):\n'


def _prepare_role(state, project_id, role, prompt, timeout, skill_names, recall, template, freeze=None, *, effort=None):
    if role not in agents.ROLE_CAPABILITIES:
        raise ValueError(f"Unknown agent role: {role}")
    if not prompt.strip() or not 1 <= timeout <= MAX_AGENT_WALL_SECONDS:
        raise ValueError(f"Require a prompt and timeout of 1–{MAX_AGENT_WALL_SECONDS} seconds")
    project = state.project(project_id)
    configuration = projects.effective_configuration(project)
    context = {"skills": [], "memories": []}
    task = prompt
    if skill_names:
        import ergora.definitions.skills as skill_assets

        active = {head["name"]: head for head in skill_assets.versions(state, project_id)["active"]}
        for name in skill_names:
            if name not in active:
                raise ValueError(f"Unknown active skill: {name}")
            bundle = skill_assets.get(state, project_id, active[name]["digest"])
            resource = Path(bundle['path'])
            skill_source = resource
            if freeze is not None:
                before = inventory_tree(resource)
                target = freeze[0] / 'skills' / name
                target.parent.mkdir(exist_ok=True)
                shutil.copytree(resource, target)
                if inventory_tree(target) != before:
                    raise ValueError('Skill changed while freezing ordinary session context')
                skill_source = target
                resource = freeze[1] / 'skills' / name
            context["skills"].append({"name": name, "digest": bundle["digest"]})
            prompt += f"\n\nSelected skill {name}; resources: {resource}\n" + (skill_source / "SKILL.md").read_text(encoding="utf-8")
    if recall:
        import ergora.improvement.memory as memory

        recalled = memory.search(state, project_id, recall, limit=5, project=project)
        context["memories"] = recalled["results"]
        prompt += _RECALL_HEADING + json.dumps(recalled, ensure_ascii=False)
    binding = configuration["layers"][role]["binding"]
    if effort is not None:
        binding = routing.apply_tool_effort(binding, effort)
    validate_binding(role, binding)
    schema = None
    if template:
        from ergora.configuration import role_contracts
        contract = role_contracts.agent_contract(template)
        if role not in contract["agents"]:
            raise ValueError("This template does not use the selected agent role")
        schema = agent_definitions.result_schema(contract["agents"][role]["artifacts"], role == "reviewer")
        prompt += _TEMPLATE_ROLE_HEADING + json.dumps(
            {"requirements": contract["agents"][role], "result_schema": schema}, ensure_ascii=False)
    return prompt, schema, {'project': project_id, 'role': role, 'binding': binding,
        'requested_effort': effort, 'effective_effort': components.binding_effort(binding),
        'project_revision': project['revision'], 'context': context, 'template': template,
        'suffix': prompt[len(task):], 'schema': schema}, configuration


_RESTRICTED_MODES = ("text-only", "task-mcp", "workspace-task-mcp")


def check_restricted_permissions(permissions: dict, mode: str, *, leaf: dict | None = None) -> None:
    """Require the same declared authority for preview and execution."""
    contracts.validate(mode, {"enum": list(_RESTRICTED_MODES)}, "Composition call mode")
    if permissions["network"] != [] and (mode == "text-only" or leaf is None
            or leaf.get("permissions") != permissions or not web_search_granted(leaf)):
        raise ValueError("Only explicitly authorized Task MCP leaves can request web_search network access")
    if mode == "workspace-task-mcp":
        write_scopes = permissions["write"]
        if not (isinstance(write_scopes, list) and "workspace" in write_scopes and permissions["shell"]):
            raise ValueError("Workspace Task MCP requires full workspace write ('workspace') and shell permissions")
        return
    if any(permissions[name] for name in ("write", "shell")):
        label = {"text-only": "Text-only", "task-mcp": "Task MCP"}[mode]
        raise ValueError(f"{label} calls cannot satisfy write or shell requests; use a read-only leaf")


def _admit_input(state: State, project_id: str, source: Path, *, backend: str | None,
                 model: str | None, reason: str | None, mode: str | None, codex_config: Path | None,
                 requires_mcp: bool,
                 effort: str | None = None, use_project_bindings: bool = False,
                 allow_provider_switch: bool = False,
                 binding_override: dict | None = None, input_digest: str | None = None,
                 _fixed_check_proof: dict | None = None) -> tuple[dict, dict]:
    """One current admission produces both the preview and the persisted call contract."""
    prepared = workflow_definitions.inspect_input(source, material=True, expected_digest=input_digest)
    request = prepared['request']
    fixed = fixed_check_review(prepared['composition'])
    if fixed is not None:
        proof = _fixed_check_proof
        if (not isinstance(proof, dict) or proof.get('status') != 'validated' or proof.get('project') != project_id
                or proof.get('instance') != fixed[1]['path'] or request['instance'] != fixed[1]['path']
                or request['input_origin'] != 'workflow-port' or input_digest is None):
            raise ValueError('Fixed-check review input requires its gated graph coordinator')
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == request["instance"])
    projections = workflow_definitions.preset_leaf_projections_for_root(prepared["composition"]["root"], leaves=[leaf])
    preset_mode = projections.get(leaf["path"]) if projections else None
    envelope_mode = (prepared.get("leaf_envelope") or {}).get("leaf_projection")
    if preset_mode == "blind_problem_brief" and envelope_mode not in (None, "blind_problem_brief"):
        raise ValueError("Leaf envelope cannot widen preset-locked blind_problem_brief projection")
    if preset_mode == "fact_rich_narrative_blind" and envelope_mode not in (
        None, "fact_rich_narrative_blind", "blind_problem_brief",
    ):
        raise ValueError("Leaf envelope cannot widen preset-locked fact_rich_narrative_blind projection")
    effective_projection = envelope_mode or preset_mode
    if effective_projection == "blind_problem_brief":
        perms = leaf["permissions"]
        forbidden = (
            blind_permissions_forbidden(perms)
            if preset_mode == "blind_problem_brief"
            else (not isinstance(perms, dict) or any(perms.get(k) for k in ("write", "shell", "network")))
        )
        if forbidden or mode not in (None, "text-only", "task-mcp"):
            raise ValueError("Blind problem brief requires offline text-only permissions without workspace access")
        mode = "text-only"
    elif effective_projection == "fact_rich_narrative_blind":
        if fact_rich_blind_permissions_forbidden(leaf["permissions"]) or mode not in (None, "task-mcp"):
            raise ValueError("Fact-rich narrative-blind projection requires offline read-only task-mcp permissions")
        mode = "task-mcp"
        requires_mcp = True
    return prepared, _admission(state, project_id, prepared, backend=backend, model=model, effort=effort,
        reason=reason, mode=mode, codex_config=codex_config, use_project_bindings=use_project_bindings,
        allow_provider_switch=allow_provider_switch,
        binding_override=binding_override, requires_mcp=requires_mcp)


def _admission(state, project_id, prepared, *, backend, model, reason, mode, codex_config, binding_override,
               effort=None, use_project_bindings=False, allow_provider_switch=False, requires_mcp=False):
    """Share selection and evidence, while each caller owns its authority checks."""
    sealed = bool(prepared["request"].get("operator_evidence"))
    if sealed and mode not in (None, "task-mcp", "workspace-task-mcp"):
        raise ValueError("This input delivers its sealed operator evidence through task-mcp")
    project = state.project(project_id)
    leaf = next(item for item in prepared['composition']['instances'] if item['path'] == prepared['request']['instance'])
    permissions = leaf['permissions']
    reference = leaf["ref"]
    definition = agent_definitions.library(workflow_definitions.input_assets(prepared)).get(reference["id"], reference["version"])
    agent_definitions.validate_admission(definition)
    if allow_provider_switch and (not isinstance(reason, str) or not reason.strip()):
        raise ValueError("Provider switch requires an explicit non-empty backend reason")
    binding, binding_source = routing.resolve_leaf_binding(
        project,
        leaf,
        routing.LeafBindingRequest(
            backend=backend,
            model=model,
            effort=effort,
            use_project_bindings=use_project_bindings,
            binding_override=binding_override,
        ),
    )
    policy, diagnostic = _composition_policy(
        leaf, binding, mode,
        (codex_config, allow_provider_switch), prompt_bytes=prepared["request"]["prompt_bytes"],
        required=requires_mcp or sealed,
    )
    mode = policy["mode"]
    chain = []
    path = leaf["path"]
    instances = {item["path"]: item for item in prepared["composition"]["instances"]}
    while path is not None:
        item = instances[path]
        chain.append({"path": path, "permissions": item["permissions"]})
        path = item["parent"]
    policy.update(requested_permissions=permissions,
                  permission_ceilings=[{"path": "supplied-grant", "permissions": prepared["request"]["grant"]["permissions"]},
                                       *reversed(chain)],
                  read_scope_semantics=("Declared upper bounds; actual guarantees are in capabilities" if mode == "workspace-task-mcp" else
                                        "Permission paths are upper bounds; only declared fixed resources are provided"),
                  sdk_check="top-level package presence only; actual compatibility/readiness checked during run" if mode in ("task-mcp", "workspace-task-mcp") else "not required")
    effective_reason = reason or (
        "operator-selected override" if backend or model or effort
        else (binding_source if binding_source != "definition-selected" else "definition-selected backend")
    )
    document = {"schema_version": 1, "kind": "composition-admission", "project": project_id,
        "project_revision": project["revision"], "role": leaf["role"], "binding": binding,
        "requested_effort": effort if binding_override is None else components.binding_effort(binding),
        "effective_effort": components.binding_effort(binding),
        "requested_binding": leaf["backend_request"], "backend_reason": effective_reason,
        "input_digest": prepared["digest"], "input_request": prepared["request"],
        "prompt_sha256": prepared["request"]["prompt_sha256"],
        "context": {"resources": [{key: value for key, value in resource.items() if key != "text"}
                                  for resource in leaf["resources"]]},
        "policy": policy, "formal_execution_authorized": False}
    if diagnostic:
        document["diagnostics"] = [diagnostic]
    if allow_provider_switch:
        document["provider_switch_authorized"] = True
    return document


def _validate_leaf_minimum(leaf: dict, binding: object, allow_provider_switch: bool) -> None:
    try:
        components.validate_agent_minimum(
            binding, leaf.get('invocation_minimum'), allow_provider_switch=allow_provider_switch,
        )
    except ValueError as error:
        raise ValueError(f"Leaf {leaf['path']} (role={leaf['role']}): {error}") from error


def _composition_policy(leaf, binding, mode, policy_options, *, required, prompt_bytes: int | None = None):
    codex_config, allow_provider_switch = (
        policy_options if isinstance(policy_options, tuple) else (policy_options, False)
    )
    search = leaf["permissions"]["network"] == ["web_search"]
    check_restricted_permissions(leaf["permissions"], mode or ("task-mcp" if search else "text-only"), leaf=leaf)
    agents.validate_binding(leaf['role'], binding, formal=True)
    _validate_leaf_minimum(leaf, binding, allow_provider_switch)
    adapter = agent_backends.for_binding(binding, {"codex": {"config": codex_config}})
    mode, diagnostic = agent_backends.scoped_mode(
        mode, adapter=adapter, path=leaf["path"], required=required or search,
        check_available=mcp_scope.check_available,
    )
    if prompt_bytes is not None:
        adapter.check_prompt_size(mode, prompt_bytes)
    policy = adapter.composition_policy(mode)
    if search:
        policy["capabilities"]["task_mcp"]["tools"] = mcp_scope.scope_tools(None, None, web_search=True)
    return policy, diagnostic


def preflight_graph_leaf(leaf, codex_config, *, binding=None, allow_provider_switch=False,
                         mode=None, prompt_bytes: int | None = None, external_artifacts=None, repo_view=None):
    """Check the selected mode and any compiled prompt length before graph execution."""
    if repo_view is not None and "workspace" not in leaf["permissions"]["read"]:
        raise ValueError("Repository view requires an explicit workspace read grant")
    selected = binding if binding is not None else leaf['backend_request']
    _composition_policy(
        leaf, selected, mode,
        (codex_config, allow_provider_switch), prompt_bytes=prompt_bytes,
        required=bool(external_artifacts) or repo_view is not None,
    )


def check_input(state: State, project_id: str, source: Path, *, backend: str | None = None,
                model: str | None = None, effort: str | None = None, reason: str | None = None,
                mode: str | None = None, codex_config: Path | None = None, input_digest: str | None = None,
                use_project_bindings: bool = False,
                allow_provider_switch: bool = False,
                external_artifacts: dict | None = None,
                repo_view: dict | None = None) -> dict:
    """Current admission only: no model, server, run record or formal authorization."""
    prepared, document = _admit_input(state, project_id, source, backend=backend, model=model, effort=effort,
                               requires_mcp=bool(external_artifacts) or repo_view is not None,
                               reason=reason, mode=mode, codex_config=codex_config, input_digest=input_digest,
                               use_project_bindings=use_project_bindings,
                               allow_provider_switch=allow_provider_switch)
    run_delivery._bind_scope_grant(state, document, mode, external_artifacts, repo_view, prepared=prepared)
    mode = str(document["policy"]["mode"])
    if mode == "text-only":
        leaf = next(
            item for item in prepared["composition"]["instances"]
            if item["path"] == prepared["request"]["instance"]
        )
        attachments = mcp_scope.uninlined_skill_attachments(workflow_definitions.input_assets(prepared), leaf)
        if attachments:
            document.setdefault("diagnostics", []).extend([
                mcp_scope.text_only_skill_attachment_diagnostic(
                    leaf["path"], attachments, tool=str(document["binding"]["tool"]),
                )
            ])
    return document


DEFAULT_LEAF_INACTIVITY_TIMEOUT = 1200


def _validate_run_workspace(workspace: Path, workspace_identity: dict[str, Any] | None) -> tuple[Path, dict[str, Any]]:
    candidate = Path(workspace)
    if not candidate.is_absolute() or is_link(candidate) or not candidate.is_dir():
        raise ValueError("Workspace Task MCP requires an existing absolute non-symlink workspace directory")
    resolved = candidate.resolve()
    st = resolved.lstat()
    actual: dict[str, Any] = {"path": str(resolved)}
    if os.name == "posix":
        actual.update(st_dev=st.st_dev, st_ino=st.st_ino)
    if workspace_identity is not None:
        if workspace_identity.get("path") != actual["path"]:
            raise ValueError("Workspace directory differs from its admitted identity")
        if os.name == "posix" and (
            workspace_identity.get("st_dev") != actual["st_dev"]
            or workspace_identity.get("st_ino") != actual["st_ino"]
        ):
            raise ValueError("Workspace directory identity changed before launch")
    return resolved, actual
