"""Independent Agent invocations, frozen context and durable run records."""

import asyncio
import copy
import hashlib
import json
import math
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import asdict
from pathlib import Path
from threading import Thread
from typing import Any, cast, get_args

import ergora.agents.backends as agent_backends
import ergora.agents.invocation as agents
import ergora.agents.mcp as task_mcp
import ergora.configuration.projects as projects
import ergora.configuration.routing as routing
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.agent_sources as agent_sources
import ergora.improvement.document_corrections as document_corrections
from ergora._paths import IMPORT_ROOT
from ergora.agents.backend_adapters.base import ProgressEvent, TerminationReason, TokenUsage
from ergora.agents.recipient_gate import (
    RecipientBlocked,
    RecipientGate,
    require_payload_support,
)
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.configuration.bindings import validate_binding
from ergora.definitions.bundles import parse_json
from ergora.definitions.graph_contracts import fixed_check_review
from ergora.evidence.mcp_cleanup import require_same_git_repository
from ergora.graph.receipts import CampaignFiles
from ergora.identity import canonical_sha256
from ergora.runtime import budget_clock, processes
from ergora.storage.assets import fixed_file, inventory_tree, is_link, publish_directory, write_immutable_record
from ergora.storage.state import State, file_lock, now

_ATTEMPT_ARTIFACT_SUFFIXES = (
    "",
    ".input",
    ".inventory.json",
    ".protocol",
    ".scope.json",
    ".mcp-native.jsonl",
    ".mcp-preflight.jsonl",
    ".mcp-preflight.stderr",
    ".cwd",
    ".wall.json",
    ".preparation-cleanup",
)


def attempt_artifact_paths(state: Any, run_id: str) -> list[Path]:
    """Enumerate every native run directory, working directory, or sidecar path owned by run_id."""
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError(f"Invalid native attempt identifier: {run_id!r}")
    storage = Path(state.root) / "runs"
    paths = [storage / f"{run_id}{suffix}" for suffix in _ATTEMPT_ARTIFACT_SUFFIXES]
    seen = {item.name for item in paths}
    prefix = f"{run_id}."
    if storage.is_dir():
        with suppress(OSError), os.scandir(storage) as entries:
            for entry in entries:
                if entry.name.startswith(prefix) and entry.name not in seen:
                    seen.add(entry.name)
                    paths.append(storage / entry.name)
    return paths

_MAX_SESSION_TURNS = 10_000
_PROCESS_START_FIELDS = frozenset({'process_start_receipt', 'process_start_sha256'})
_RECALL_HEADING = '\n\nProject observations with provenance (verify their applicability):\n'
_TEMPLATE_ROLE_HEADING = '\n\nTemplate role requirements (return exactly one matching JSON object):\n'


def _record_pre_launch_stage_timing(
    document: dict[str, Any],
    output: Path,
    mode: str,
    *,
    error_kind: str | None = None,
) -> None:
    if "stage_timing" in document:
        return
    binding = document.get("binding")
    backend = binding["tool"] if isinstance(binding, dict) and isinstance(binding.get("tool"), str) else "unknown"
    protocol = output.with_name(output.name + ".protocol")
    if error_kind == "FileNotFoundError" and isinstance(binding, dict) and protocol.is_dir() and not is_link(protocol):
        agents.record_telemetry(document, output, agent_backends.for_binding(binding))
    timing = agents.build_pre_launch_stage_timing(
        backend,
        mode,
        str(document.get("status", "failed")),
        document.get("started") if isinstance(document.get("started"), str) else None,
        error_kind,
    )
    try:
        if output.is_dir() and not output.is_symlink():
            document["stage_timing_sha256"] = agents.write_stage_timing(output, timing)
            document["stage_timing"] = timing
        else:
            document["stage_timing"] = timing
    except (OSError, ValueError, TypeError, RecursionError) as write_error:
        document["stage_timing"] = {
            "available": False,
            "state": "write_failed",
            "error": f"Stage timing sidecar unavailable ({type(write_error).__name__})",
        }
        document.pop("stage_timing_sha256", None)


def _store(state: State, document: dict) -> None:
    with state.connect() as db:
        written = db.execute("INSERT INTO agent_runs VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET document=excluded.document "
                             "WHERE agent_runs.project=excluded.project",
                             (document["id"], document["project"], json.dumps(document)))
        if written.rowcount != 1:
            raise ValueError('Agent run ID belongs to another project')


@contextmanager
def _preserve_escaping_error(escaping: BaseException | None, operation: str) -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        if escaping is None:
            raise
        escaping.add_note(f'{operation}: {type(error).__name__}: {error}')


def _prepare_role(state, project_id, role, prompt, timeout, skill_names, recall, template, freeze=None):
    if role not in agents.ROLE_CAPABILITIES:
        raise ValueError(f"Unknown agent role: {role}")
    if not prompt.strip() or not 1 <= timeout <= 3600:
        raise ValueError("Require a prompt and timeout of 1–3600 seconds")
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
        'project_revision': project['revision'], 'context': context, 'template': template,
        'suffix': prompt[len(task):], 'schema': schema}, configuration


def run_agent(state: State, project_id: str, role: str, prompt: str, timeout: int = 300,
              skill_names: list[str] | None = None, recall: str | None = None,
              template: str | None = None, *, session_intent: str | None = None,
              expected_revision: int | None = None, codex_config: Path | None = None,
              active_fixed_check: Path | None = None) -> dict:
    active_locator = None
    if active_fixed_check is not None:
        from ergora.agents import active_fixed_check as active
        if session_intent is None or codex_config is None or role != 'reviewer' or template is not None:
            raise ValueError('Active fixed-check delivery requires a persistent plain reviewer session and explicit Codex configuration')
        active_locator = active.read_locator(active_fixed_check)
    if session_intent is not None:
        return _start_session(state, project_id, role, prompt, timeout, skill_names, recall, template,
                              session_intent, expected_revision, codex_config, active_locator)
    prepared, schema, document, configuration = _prepare_role(state, project_id, role, prompt, timeout, skill_names, recall, template)
    document.pop('suffix')
    document.pop('schema')
    run_id = uuid.uuid4().hex
    output = state.root / 'runs' / run_id
    invocation_entered = False
    escaping = None
    document.update(id=run_id, started=now(), status='running',
                    configuration=configuration,
                    prompt_sha256=hashlib.sha256(prepared.encode()).hexdigest())
    _store(state, document)
    try:
        cwd = Path(state.project(project_id)['repo'])
        invocation_entered = True
        document.update(agents.invoke(document['binding'], role, prepared, cwd, output, timeout, schema,
                                      codex_config=codex_config))
    except (OSError, ValueError) as error:
        document.update(status='failed', error=str(error))
        _record_pre_launch_stage_timing(document, output, 'native', error_kind=type(error).__name__)
    except BaseException as error:
        escaping = error
        document.update(status='unknown' if invocation_entered else 'failed', error=f'{type(error).__name__}: {error}')
        raise
    finally:
        with _preserve_escaping_error(escaping, 'Could not store original Agent outcome'):
            document['finished'] = now()
            _store(state, document)
    return document


_RESTRICTED_MODES = ("text-only", "task-mcp", "workspace-task-mcp")


def check_restricted_permissions(permissions: dict, mode: str) -> None:
    """Require the same declared authority for preview and execution."""
    contracts.validate(mode, {"enum": list(_RESTRICTED_MODES)}, "Composition call mode")
    if mode == "workspace-task-mcp":
        if permissions["network"]:
            raise ValueError("Workspace Task MCP calls cannot satisfy network requests")
        write_scopes = permissions["write"]
        if not (isinstance(write_scopes, list) and "workspace" in write_scopes and permissions["shell"]):
            raise ValueError("Workspace Task MCP requires full workspace write ('workspace') and shell permissions")
        return
    if any(permissions[name] for name in ("write", "shell", "network")):
        label = {"text-only": "Text-only", "task-mcp": "Task MCP"}[mode]
        raise ValueError(f"{label} calls cannot satisfy write, shell or network requests; use a read-only leaf")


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
    check_restricted_permissions(leaf["permissions"], mode if mode is not None else "text-only")
    if mode in (None, "task-mcp"):
        projections = workflow_definitions.preset_leaf_projections_for_root(
            prepared["composition"]["root"], leaves=[leaf],
        )
        if projections and projections.get(leaf["path"]) == "blind_problem_brief":
            mode = "text-only"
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
    agents.validate_binding(leaf['role'], binding, formal=True)
    _validate_leaf_minimum(leaf, binding, allow_provider_switch)
    adapter = agent_backends.for_binding(binding, {"codex": {"config": codex_config}})
    mode, diagnostic = agent_backends.scoped_mode(
        mode, adapter=adapter, path=leaf["path"], required=required,
        check_available=task_mcp.check_available,
    )
    if prompt_bytes is not None:
        adapter.check_prompt_size(mode, prompt_bytes)
    return adapter.composition_policy(mode), diagnostic


def preflight_graph_leaf(leaf, codex_config, *, binding=None, allow_provider_switch=False,
                         mode=None, prompt_bytes: int | None = None, external_artifacts=None, repo_view=None):
    """Check the selected mode and any compiled prompt length before graph execution."""
    check_restricted_permissions(leaf["permissions"], mode if mode is not None else "text-only")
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
    _bind_scope_grant(state, document, mode, external_artifacts, repo_view)
    mode = str(document["policy"]["mode"])
    if mode == "text-only":
        leaf = next(
            item for item in prepared["composition"]["instances"]
            if item["path"] == prepared["request"]["instance"]
        )
        attachments = task_mcp.uninlined_skill_attachments(workflow_definitions.input_assets(prepared), leaf)
        if attachments:
            document.setdefault("diagnostics", []).extend([
                task_mcp.text_only_skill_attachment_diagnostic(
                    leaf["path"], attachments, tool=str(document["binding"]["tool"]),
                )
            ])
    return document


DEFAULT_LEAF_INACTIVITY_TIMEOUT = 1200


def task_mcp_grant_digest(*, external_artifacts: dict | None = None, repo_view: dict | None = None) -> str:
    """Return the descriptor digest to reserve before dispatch and match at readback."""
    return canonical_sha256({"external_artifacts": external_artifacts or {}, "repo_view": repo_view})


def _native_input_digest(input_digest, grant, wall_digest=None):
    binding = {"input_digest": input_digest, "scope_grant_sha256": grant}
    if wall_digest is not None:
        binding["wall_grant_sha256"] = wall_digest
    return canonical_sha256(binding)


def _verify_task_mcp_common(
    state: State,
    project_id: str,
    run_id: str,
    *,
    input_digest: str,
    instance: str,
    parent_run_id: str | None = None,
    dispatch_round: int | None = None,
    grant_sha256: str | None = None,
    expected_status: str = "succeeded",
    allowed_modes: tuple[str, ...] = ("task-mcp", "workspace-task-mcp"),
) -> dict[str, Any]:
    agent_sources.session_id(run_id, "Agent run ID")
    run = agent_sources.record(state, project_id, run_id)
    directory = state.root / "runs"
    prepared = workflow_definitions.inspect_input(directory / (run_id + ".input"), material=True,
        expected_digest=input_digest, expected_owner=run.get("inventory_root"))
    envelope = prepared.get("leaf_envelope", {})
    policy = run.get("policy")
    if (run.get("status") != expected_status
            or run.get("kind") != "composition-agent-run" or run.get("formal_execution_authorized") is not False
            or not isinstance(policy, dict) or policy.get("mode") not in allowed_modes or prepared["request"]["instance"] != instance
            or run.get("input_request") != prepared["request"] or run.get("input_digest") != input_digest
            or envelope.get("parent_run_id") != parent_run_id or envelope.get("dispatch_round") != dispatch_round
            or (dispatch_round is not None and type(dispatch_round) is not int)):
        raise ValueError("Task MCP attempt differs from the original run, round or leaf input")
    native = run.get("task_mcp")
    if not isinstance(native, dict) or not all(isinstance(native.get(k), dict) for k in ("scope", "preflight", "native")):
        raise ValueError("Original Task MCP receipt is incomplete")
    path = directory / (run_id + ".scope.json")
    digest = native["scope"].get("sha256")
    scope = task_mcp.read_scope(path, digest)
    repo = scope.get("repo_view")
    external = {**scope.get("external_artifacts", {}), **scope.get("packet_files", {})}
    grant = task_mcp_grant_digest(external_artifacts=external, repo_view=repo)
    wall = run.get("wall_grant_sha256")
    reservation = _wall_reservation(state, run_id)
    if (reservation != run.get("wall_reservation") or wall != native["scope"].get("wall_grant_sha256")
            or (reservation is not None and wall is None) or (wall is not None and wall != _wall_digest(run))):
        raise ValueError("Task MCP wall grant differs from its original reservation")
    if external or repo is not None or wall is not None:
        binding = {"native_input_sha256": _native_input_digest(input_digest, grant, wall)}
        if external or repo is not None:
            binding["scope_grant_sha256"] = grant
        if wall is not None:
            binding["wall_grant_sha256"] = wall
        if any(run.get(k) != value or native["scope"].get(k) != value for k, value in binding.items()):
            raise ValueError("Task MCP descriptor binding differs from the reserved native input")
    def _same_run_file(recorded: object, actual: Path) -> bool:
        return (isinstance(recorded, str)
                and Path(recorded).name == actual.name
                and Path(recorded).parent.name == actual.parent.name)

    if (scope["run_id"] != run_id or scope["instance"] != instance or scope["input_digest"] != input_digest
            or grant != (grant_sha256 if grant_sha256 is not None else task_mcp_grant_digest())
            or not _same_run_file(native["scope"].get("path"), path) or native["scope"].get("input_digest") != input_digest
            or native["scope"].get("instance") != instance
            or native["scope"].get("files") != len(scope["files"]) + len(external or {}) + len((repo or {}).get("files", {}))
            or policy.get("capabilities", {}).get("task_mcp", {}).get("tools") != scope["tools"]
            or native["preflight"].get("tools") != scope["tools"] or native["preflight"].get("initialized") is not True):
        raise ValueError("Task MCP scope differs from the reserved input or frozen grant")
    task_mcp.verify_input_inventory(prepared, scope, path)
    binding = run.get("binding")
    if not isinstance(binding, dict):
        raise ValueError("Invalid run binding")
    adapter = agent_backends.for_binding(binding)
    response_limit = adapter.max_task_mcp_response_bytes()
    if response_limit is not None and "max_response_bytes" in scope and scope["max_response_bytes"] > response_limit:
        raise ValueError("Task MCP scope response limit exceeds backend ceiling")
    with task_mcp.ResourceView(scope, scope=path) as view:
        view.verify_external_contents()
    preflight_path = directory / (run_id + ".mcp-preflight.jsonl")
    preflight_cleanup = task_mcp.verify_preflight(preflight_path, digest, scope, native["preflight"])
    audit_path = directory / (run_id + ".mcp-native.jsonl")
    raw = task_mcp.read_audit(audit_path)
    receipt = task_mcp.native_receipt(raw, audit_path, digest, expected_tools=scope["tools"])
    if not task_mcp.same_receipt(native["native"], receipt, audit_path):
        raise ValueError("Task MCP native audit differs from the recorded receipt")
    delivered = adapter.delivered_task_mcp_read_digests(directory / run_id, scope)
    cleanup = task_mcp.verify_cleanup(raw, digest)
    return {
        "run": run,
        "scope": scope,
        "grant": grant,
        "digest": digest,
        "receipt": receipt,
        "preflight_cleanup": preflight_cleanup,
        "raw": raw,
        "delivered": delivered,
        "cleanup": cleanup,
    }


def verify_task_mcp_receipt(state: State, project_id: str, run_id: str, *, input_digest: str, instance: str,
                            parent_run_id: str | None = None, dispatch_round: int | None = None,
                            grant_sha256: str | None = None) -> dict:
    """Reopen an original successful restricted attempt using the owner's reserved identities and grant."""
    common = _verify_task_mcp_common(
        state, project_id, run_id, input_digest=input_digest, instance=instance,
        parent_run_id=parent_run_id, dispatch_round=dispatch_round, grant_sha256=grant_sha256,
    )
    return {
        "run_id": run_id, "instance": instance, "parent_run_id": parent_run_id, "dispatch_round": dispatch_round,
        "input_digest": input_digest, "grant_sha256": common["grant"], "scope_sha256": common["digest"],
        "native": common["receipt"], "preflight_cleanup": common["preflight_cleanup"],
        "coverage": task_mcp.verify_reads(common["scope"], common["raw"], delivered_output_digests=common["delivered"]),
        "external_reads": _external_read_receipts(common["scope"], common["raw"], common["delivered"]),
        "cleanup": common["cleanup"],
    }


def verify_rejected_task_mcp_delivery(state: State, project_id: str, run_id: str, *, input_digest: str, **identity) -> None:
    """A rejected trial still needs intact delivery and cleanup before a read-only retry."""
    common = _verify_task_mcp_common(
        state, project_id, run_id, input_digest=input_digest, expected_status="failed", allowed_modes=("task-mcp",), **identity,
    )
    task_mcp.verify_reads(common["scope"], common["raw"], delivered_output_digests=common["delivered"])


def verify_task_mcp_incomplete_delivery_receipt(
    state: State, project_id: str, run_id: str, *, input_digest: str, instance: str,
    parent_run_id: str | None = None, dispatch_round: int | None = None,
    grant_sha256: str | None = None, verify_external: Callable[[dict], None] | None = None,
) -> dict:
    """Verify an intact read-only attempt failed specifically from confirmed incomplete evidence delivery."""
    common = _verify_task_mcp_common(
        state, project_id, run_id, input_digest=input_digest, instance=instance,
        parent_run_id=parent_run_id, dispatch_round=dispatch_round, grant_sha256=grant_sha256,
        expected_status="failed", allowed_modes=("task-mcp",),
    )
    run = common["run"]
    host_val = run.get("host_validation")
    if (
        not isinstance(host_val, dict)
        or host_val.get("failure_kind") != task_mcp.INCOMPLETE_EVIDENCE_DELIVERY
        or host_val.get("provider_status") != "succeeded"
    ):
        raise ValueError("Task MCP failed attempt is not a verified incomplete_evidence_delivery failure")
    try:
        task_mcp.verify_reads(common["scope"], common["raw"], delivered_output_digests=common["delivered"])
        if verify_external:
            verify_external(_external_read_receipts(common["scope"], common["raw"], common["delivered"]))
    except task_mcp.IncompleteResourceCoverageError as coverage_error:
        return {
            "run_id": run_id,
            "instance": instance,
            "scope_sha256": common["digest"],
            "cleanup": common["cleanup"],
            "missing_resources": coverage_error.missing,
            "error": str(coverage_error),
        }
    raise ValueError("Task MCP incomplete_evidence_delivery failure disagrees with complete audit coverage")


def _external_read_receipts(scope: dict, raw: bytes, delivered: frozenset[str] | None) -> dict[str, dict[str, Any]]:
    external = scope.get("external_artifacts") or {}
    if not external:
        return {}
    events = task_mcp.parse_audit_events(raw, "Native resource read audit")
    reads: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.get("method") != "tools/call" or event.get("success") is not True or event.get("tool") != "read":
            continue
        read_info = event.get("read")
        if not isinstance(read_info, dict) or read_info.get("kind") != "external_artifact":
            continue
        uri = read_info.get("uri")
        if not isinstance(uri, str) or uri not in external:
            continue
        op = event.get("operation")
        out_sha = op.get("output_sha256") if isinstance(op, dict) else None
        if delivered is not None and out_sha not in delivered:
            continue
        handle = external[uri]["handle"]
        identity = {"sha256": handle["sha256"], "size": handle["size_bytes"]}
        validated = task_mcp.validated_read_range({uri: identity}, event)
        if validated:
            reads.setdefault(uri, {**identity, "intervals": []})["intervals"].append(validated[1])
    return reads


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


def _bind_scope_grant(state, document, requested, external_artifacts, repo_view):
    if not external_artifacts and repo_view is None:
        return
    policy = document["policy"]
    if repo_view is not None:
        if "workspace" not in policy["requested_permissions"]["read"]:
            raise ValueError("Repository view requires a workspace read grant")
        require_same_git_repository(repo_view.get("repository"), state.project(document["project"])["repo"])
        task_mcp.verify_repo_materialization(repo_view, check_git=True)
        view_cap = {
            "status": "enforced", "effective": "repo-ro", "commit": repo_view["commit"],
            "materialization_sha256": repo_view["materialization_sha256"],
            **({"overlay_sha256": repo_view["overlay_sha256"]} if "overlay" in repo_view else {})}
        if policy["mode"] == "workspace-task-mcp":
            policy["capabilities"]["repo_view_read"] = view_cap
        else:
            policy["capabilities"]["workspace_read"] = view_cap
    policy.update(requested_mode=requested, effective_mode=policy["mode"])
    policy["capabilities"]["task_mcp"]["tools"] = task_mcp.scope_tools(external_artifacts, repo_view)
    grant = task_mcp_grant_digest(external_artifacts=external_artifacts, repo_view=repo_view)
    document.update(scope_grant_sha256=grant, native_input_sha256=_native_input_digest(document["input_digest"], grant))


def reserve_input_wall(state: State, project_id: str, run_id: str, *, parent_run_id: str, dispatch_round: int,
                       instance: str, input_digest: str, max_timeout_seconds: int, deadline: float) -> None:
    """Publish the coordinator's already booked monotonic deadline before dispatching its original attempt."""
    agent_sources.session_id(run_id, "Agent run ID")
    contracts.validate(max_timeout_seconds, {"type": "integer", "minimum": 1, "maximum": 86400}, "Run wall grant")
    if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline > time.monotonic() + max_timeout_seconds:
        raise ValueError("Reserved deadline exceeds the original run wall grant")
    record = {"project": project_id, "run_id": run_id, "parent_run_id": parent_run_id, "dispatch_round": dispatch_round,
              "instance": instance, "input_digest": input_digest, "max_timeout_seconds": max_timeout_seconds,
              "deadline": deadline, "boot_id": budget_clock.read_clock()[0]}
    write_immutable_record(state.root / "runs" / (run_id + ".wall.json"), record)


def _wall_reservation(state, run_id):
    directory, name = state.root / "runs", run_id + ".wall.json"
    if not os.path.lexists(directory / name):
        return None
    with fixed_file(directory, name, "Native wall grant") as (stream, details):
        if details.st_size > 8192:
            raise ValueError("Oversized native wall grant")
        record = json.loads(stream.read(8193))
        if not isinstance(record, dict):
            raise ValueError("Invalid native wall grant")
        return record


def _wall_digest(document):
    return canonical_sha256({"run_id": document["id"], "input_digest": document["input_digest"],
        "max_timeout_seconds": document["max_timeout_seconds"], "deadline_monotonic": document["deadline_monotonic"],
        "reservation": document.get("wall_reservation")})


def _input_wall(state, document, prepared, maximum, timeout, deadline, remaining, started):
    run_id = document["id"]
    reservation = _wall_reservation(state, run_id)
    ceiling = 3600
    if reservation is not None:
        envelope = prepared.get("leaf_envelope") or {}
        identity = {"project": document["project"], "run_id": run_id, "instance": prepared["request"]["instance"],
                    "input_digest": prepared["digest"], "parent_run_id": envelope.get("parent_run_id"),
                    "dispatch_round": envelope.get("dispatch_round"), "boot_id": budget_clock.read_clock()[0]}
        if not envelope or any(reservation.get(k) != v for k, v in identity.items()):
            raise ValueError("Native wall grant differs from the original attempt or input")
        ceiling = reservation["max_timeout_seconds"]
        contracts.validate(ceiling, {"type": "integer", "minimum": 1, "maximum": 86400}, "Reserved run wall grant")
        document["wall_reservation"] = reservation
    if maximum is not None:
        contracts.validate(maximum, {"type": "integer", "minimum": 1, "maximum": ceiling}, "Run wall grant")
        ceiling = maximum
    if all(value is None for value in (reservation, maximum, timeout, deadline, remaining)):
        return None
    if timeout is not None:
        contracts.validate(timeout, {"type": "integer", "minimum": 1, "maximum": ceiling}, "Agent timeout")
    limits = [started + (timeout or ceiling)]
    if reservation is not None:
        limits.append(reservation["deadline"])
    if deadline is not None:
        limits.append(deadline)
    if not all(math.isfinite(value) for value in limits):
        raise ValueError("Native wall deadline must be finite")
    document.update(max_timeout_seconds=ceiling, deadline_monotonic=min(limits))
    document["wall_grant_sha256"] = _wall_digest(document)
    return min(limits)


class _NativeWallExpired(ValueError):
    pass


def _parent_remaining(remaining):
    value = remaining()
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Remaining run wall time must be finite")
    return value


def _record_host_validation_failure(
    document: dict[str, Any],
    *,
    failure_kind: str,
    error_message: str,
    diagnostic: dict[str, Any] | None = None,
) -> None:
    document["status"] = "failed"
    document["error"] = error_message
    document["failure_kind"] = failure_kind
    if diagnostic is not None:
        document["failure_diagnostic"] = diagnostic
    host_val: dict[str, Any] = {
        "status": "failed",
        "failure_kind": failure_kind,
        "provider_status": "succeeded",
        "error": error_message,
    }
    if diagnostic is not None:
        host_val["diagnostic"] = diagnostic
    document["host_validation"] = host_val


def _apply_native_coverage_validation(
    document: dict[str, Any],
    output: Path,
    scope: dict[str, Any],
    native_audit: Path,
) -> dict:
    """Detect confirmed incomplete mandatory coverage on read-only task-mcp runs before persisting success."""
    try:
        scope_doc = task_mcp.read_scope(Path(scope["path"]), scope["sha256"])
        audit_raw = task_mcp.read_audit(native_audit)
        task_mcp.verify_cleanup(audit_raw, scope["sha256"])
        adapter = agent_backends.for_binding(document["binding"])
        delivered = adapter.delivered_task_mcp_read_digests(output, scope_doc)
        task_mcp.verify_reads(scope_doc, audit_raw, delivered_output_digests=delivered)
        return _external_read_receipts(scope_doc, audit_raw, delivered)
    except task_mcp.IncompleteResourceCoverageError as error:
        _record_host_validation_failure(document, failure_kind=task_mcp.INCOMPLETE_EVIDENCE_DELIVERY,
                                        error_message=str(error), diagnostic=error.diagnostic())
        return {}


def _apply_post_validation(
    document: dict[str, Any], output: Path, delivery: dict,
    post_validate: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None],
) -> None:
    """Run host-owned validation before persisting native success, preserving provider artifacts/telemetry."""
    expected_sha = document.get("result_sha256")
    raw = agent_sources.artifact(output, "result.json", 8_388_608)
    if not isinstance(expected_sha, str) or hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Completed native result.json digest differs from recorded result_sha256")
    parsed = parse_json(raw.decode("utf-8"), "Agent result", finite=True, bounded=True)
    if not isinstance(parsed, dict):
        raise ValueError("Completed native result.json must decode to a JSON object")
    failure = post_validate(parsed, delivery)
    if failure is None:
        return
    _record_host_validation_failure(document, failure_kind=failure["failure_kind"],
                                    error_message=failure["error"], diagnostic=failure["diagnostic"])


def run_input(state: State, project_id: str, source: Path, timeout: int | None = None, *,
              inactivity_timeout: int | None = None, timeout_sources: dict[str, str] | None = None,
              max_timeout_seconds: int | None = None, external_artifacts: dict | None = None, repo_view: dict | None = None,
              on_progress: Callable[[ProgressEvent], None] | None = None,
              backend: str | None = None, model: str | None = None, effort: str | None = None,
              reason: str | None = None, codex_config: Path | None = None, mode: str | None = None,
              use_project_bindings: bool = False,
              allow_provider_switch: bool = False, binding_override: dict | None = None,
              result_schema: dict | None = None, env: dict | None = None,
              codex_bin: str = "codex", supervised: bool = False,
              input_digest: str | None = None, stop_requested=None, remaining=None,
              record_lifecycle: bool = False, deadline: float | None = None, run_id: str | None = None,
              expected_revision: int | None = None, workspace: Path | None = None,
              workspace_identity: dict[str, Any] | None = None,
              workspace_lock_fd: int | None = None,
              post_validate: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None] | None = None,
              _fixed_check_proof: dict | None = None, _allow_omitted_response: bool = False) -> dict:
    """Run a restricted leaf through explicit admission and retain its original authority."""
    started = time.monotonic()
    external_artifacts, repo_view = copy.deepcopy((external_artifacts, repo_view))
    resolved_workspace: Path | None = None
    verified_ws_identity: dict[str, Any] | None = None
    if mode == "workspace-task-mcp":
        if workspace is None:
            raise ValueError("Workspace Task MCP requires an explicit workspace directory")
        resolved_workspace, verified_ws_identity = _validate_run_workspace(workspace, workspace_identity)
    elif workspace is not None or workspace_identity is not None:
        raise ValueError(f"Explicit workspace directory is not allowed in {mode} mode")
    prepared, document = _admit_input(state, project_id, source, backend=backend, model=model, effort=effort,
                                      requires_mcp=bool(external_artifacts) or repo_view is not None,
                                      reason=reason, mode=mode, codex_config=codex_config,
                                      use_project_bindings=use_project_bindings,
                                      allow_provider_switch=allow_provider_switch,
                                      binding_override=binding_override, input_digest=input_digest,
                                      _fixed_check_proof=_fixed_check_proof)
    if resolved_workspace is not None:
        document["workspace_dir"] = str(resolved_workspace)
        document["workspace_identity"] = verified_ws_identity
    _bind_scope_grant(state, document, mode, external_artifacts, repo_view)
    mode = str(document["policy"]["mode"])
    document["id"] = agent_sources.session_id(run_id, "Agent run ID") if run_id is not None else uuid.uuid4().hex
    cancel_before_launch = deadline is not None
    deadline = _input_wall(state, document, prepared, max_timeout_seconds, timeout, deadline, remaining, started)
    if "wall_grant_sha256" in document:
        document["native_input_sha256"] = _native_input_digest(document["input_digest"],
            document.get("scope_grant_sha256", task_mcp_grant_digest()), document["wall_grant_sha256"])
    if deadline is None and inactivity_timeout is None and not supervised:
        inactivity_timeout = DEFAULT_LEAF_INACTIVITY_TIMEOUT
    if inactivity_timeout is not None:
        contracts.validate(inactivity_timeout, {"type": "integer", "minimum": 1,
                           "maximum": document.get("max_timeout_seconds", 3600)}, "Agent inactivity timeout")
    if timeout_sources is not None:
        document["timeout_sources"] = dict(timeout_sources)
    if expected_revision is not None and document['project_revision'] != expected_revision:
        raise ValueError('Project revision changed before the workflow leaf was admitted')
    agent_backends.attach_inference_routing(document, mode=mode, codex_config=codex_config, for_receipt=True)
    observe_direct_child_start = (run_id is not None and not supervised and mode == 'text-only'
                                  and prepared['request']['input_origin'] == 'workflow-port')
    return _run_prepared(state, prepared, document, timeout, mode=mode, codex_config=codex_config,
        result_schema=result_schema, env=env, codex_bin=codex_bin, supervised=supervised,
        workspace=resolved_workspace, workspace_lock_fd=workspace_lock_fd,
        stop_requested=stop_requested, remaining=remaining, record_lifecycle=record_lifecycle, deadline=deadline,
        cancel_before_launch=cancel_before_launch,
        observe_direct_child_start=observe_direct_child_start, inactivity_timeout=inactivity_timeout,
        on_progress=on_progress,
        external_artifacts=external_artifacts, repo_view=repo_view,
        post_validate=post_validate,
        **({'allow_omitted_response': True} if _allow_omitted_response else {}))


def run_workspace(state: State, project_id: str, source: Path, cwd: Path, authority: dict, timeout: int, *,
                  binding: dict, codex_config: Path, result_schema: dict, env: dict,
                  codex_bin: str = 'codex', supervised: bool = False) -> dict:
    """Internal stage-driver call; only the original Executor establishes authority.

    A material snapshot remains non-authorizing. There is no CLI run-input mode
    for this operation. The original monitor owns attempts, cancellation and cwd.
    """
    contracts.validate(timeout, {"type": "integer", "minimum": 1, "maximum": 3600}, "Agent timeout")
    prepared = workflow_definitions.inspect_input(source, material=True)
    leaf = next(item for item in prepared['composition']['instances'] if item['path'] == prepared['request']['instance'])
    if (authority.get('kind') != 'formal-workspace-call' or authority.get('schema_version') != 1
            or authority['input_digest'] != prepared['digest']
            or authority['prompt_sha256'] != prepared['request']['prompt_sha256']
            or authority['member'] != leaf['path'] or authority['selection']['binding'] != binding
            or Path(authority['checkout']).resolve() != cwd.resolve()
            or leaf['role'] != 'implementer' or not leaf['permissions']['write']
            or not leaf['permissions']['shell'] or leaf['permissions']['network']):
        raise ValueError('Workspace input differs from the trusted formal work call or its supported capabilities')
    mode = 'workspace-task-mcp'
    document = _admission(state, project_id, prepared, backend=None, model=None,
        reason=authority['selection']['backend_reason'], mode=mode, codex_config=codex_config, binding_override=binding)
    if {key: document['policy'][key] for key in authority['selection']['policy']} != authority['selection']['policy']:
        raise ValueError('Workspace policy changed from the frozen formal work call')
    document.update(formal_call=authority, formal_execution_authorized=True)
    return _run_prepared(state, prepared, document, timeout, mode=mode, codex_config=codex_config,
        result_schema=result_schema, env=env, codex_bin=codex_bin, supervised=supervised, workspace=cwd)


def _run_prepared(state, prepared, document, timeout, *, mode, codex_config, result_schema, env,
                  codex_bin, supervised, workspace=None, workspace_lock_fd=None, stop_requested=None, remaining=None,
                  record_lifecycle=False, deadline=None, cancel_before_launch=False, observe_direct_child_start=False,
                  allow_omitted_response=False, inactivity_timeout=None, on_progress=None,
                  external_artifacts=None, repo_view=None, post_validate=None):
    """One immutable snapshot, MCP lifecycle and native invocation evidence owner."""
    run_id = document.get("id") or uuid.uuid4().hex
    output = state.root / "runs" / run_id
    snapshot = output.with_name(run_id + ".input")
    if snapshot.resolve().is_relative_to(Path(prepared["path"]).resolve()):
        raise ValueError("Run storage cannot be inside the prepared input directory")
    schema = result_schema or agent_definitions.result_schema(["response"], document["role"] == "reviewer")
    document.update(kind="composition-agent-run", id=run_id, started=now(), status="preparing", template=None)
    if inactivity_timeout is not None:
        document["inactivity_timeout"] = inactivity_timeout
    invocation_entered = False
    escaping = None

    def wall_remaining():
        if deadline is None:
            raise RuntimeError("Run wall-clock deadline is not initialized")
        seconds = deadline - time.monotonic()
        return seconds if remaining is None else min(seconds, _parent_remaining(remaining))

    def active():
        if deadline is not None and wall_remaining() <= 0:
            raise _NativeWallExpired("Original native wall deadline expired")
        if stop_requested is not None and stop_requested():
            if cancel_before_launch:
                raise KeyboardInterrupt
            raise ValueError('Original parent stopped during composition preparation')

    def copy_resource(source, destination):
        active()
        result = workflow_definitions.copy_input_member(source, destination)
        active()
        return result

    _store(state, document)
    try:
        if record_lifecycle:
            processes.prepare_supervised()
        active()
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        if "inventory_root" in prepared:
            document["inventory_root"] = workflow_definitions.bind_input_inventory(snapshot, prepared)
        shutil.copytree(prepared["path"], snapshot, symlinks=True, copy_function=copy_resource)
        saved = workflow_definitions.inspect_input(snapshot, material=True, expected_owner=prepared.get("inventory_root"))
        active()
        if (saved["digest"] != prepared["digest"] or saved.get("inventory_root") != prepared.get("inventory_root")):
            raise ValueError("Composition input changed while copying the run snapshot")
        if record_lifecycle or mode in ("task-mcp", "workspace-task-mcp"):
            confirm_original_input(saved, active=active)
        document.update(input_path=str(snapshot))
        native_mcp = None
        scope = None
        native_audit = None
        if mode in ("task-mcp", "workspace-task-mcp"):
            adapter = agent_backends.for_binding(document["binding"])
            scope = task_mcp.freeze(
                saved, run_id, output.with_name(run_id + ".scope.json"), reference_input=True,
                external_artifacts=external_artifacts or None, repo_view=repo_view,
                max_response_bytes=adapter.max_task_mcp_response_bytes(),
            )
            scope.update({k: document[k] for k in ("scope_grant_sha256", "wall_grant_sha256", "native_input_sha256")
                          if k in document})
            active()
            document["task_mcp"] = {"scope": scope}
            _store(state, document)
            preflight = task_mcp.launch(scope, output.with_name(run_id + ".mcp-preflight.jsonl"))
            document["task_mcp"]["preflight"] = asyncio.run(task_mcp.probe(
                preflight, output.with_name(run_id + ".mcp-preflight.stderr"),
                **({'stop_requested': stop_requested, 'remaining': wall_remaining} if deadline is not None else
                   {'stop_requested': stop_requested} if stop_requested is not None else {})))
            active()
            native_audit = output.with_name(run_id + ".mcp-native.jsonl")
            native_mcp = task_mcp.launch(scope, native_audit)
        document["status"] = "running"
        _store(state, document)
        working = workspace if workspace is not None else output.with_name(run_id + ".cwd")
        if workspace is None:
            working.mkdir(mode=0o700)
        active()
        if record_lifecycle:
            document['invocation_entered'] = True
            _store(state, document)
        invoke_kwargs: dict[str, Any] = {} if on_progress is None else {'on_progress': on_progress}
        if stop_requested is not None:
            invoke_kwargs['stop_requested'] = stop_requested
        if inactivity_timeout is not None:
            invoke_kwargs['inactivity_timeout'] = inactivity_timeout
        if record_lifecycle:
            invoke_kwargs['record_lifecycle'] = True
        if observe_direct_child_start:
            invoke_kwargs['observe_direct_child_start'] = True
        if allow_omitted_response:
            invoke_kwargs['allow_omitted_response'] = True
        if workspace_lock_fd is not None and mode == "workspace-task-mcp" and sys.platform == "linux":
            invoke_kwargs['lock_fd'] = workspace_lock_fd
        if deadline is not None:
            left = wall_remaining()
            if left <= 0:
                raise _NativeWallExpired("Original native wall deadline expired")
            if not supervised:
                invoke_kwargs["deadline"] = min(deadline, time.monotonic() + left)
            # Preserve the explicit duration hint when the process also receives its absolute wall.
            if timeout is None or supervised or remaining is not None or "wall_reservation" in document:
                timeout = left
        if inactivity_timeout is not None and timeout is not None:
            invoke_kwargs["inactivity_timeout"] = min(inactivity_timeout, timeout)
        invocation_entered = True
        invoked = agents.invoke(document["binding"], document["role"], saved["prompt"], working, output,
            timeout, schema, codex_config=codex_config, mode=mode, task_mcp=native_mcp, env=env, codex_bin=codex_bin,
            supervised=supervised, **invoke_kwargs)
        start = invoked.pop('direct_child_start', None)
        document.update(invoked)
        if start is not None:
            receipt = {'binding': _process_start_binding(document, saved['request']), 'observation': start}
            document.update(process_start_receipt=receipt, process_start_sha256=agent_sources.sha(receipt))
        delivery = {}
        if mode in ("task-mcp", "workspace-task-mcp") and document["status"] == "succeeded":
            if native_audit is None or scope is None:
                raise RuntimeError("Succeeded task-mcp run requires native audit and frozen scope")
            document["task_mcp"]["native"] = task_mcp.verify_native(
                native_audit, scope["sha256"], expected_tools=document["policy"]["capabilities"]["task_mcp"]["tools"])
            if mode == "task-mcp":
                delivery["external_reads"] = _apply_native_coverage_validation(document, output, scope, native_audit)
                delivery["workspace_artifacts"] = (saved.get("leaf_envelope") or {}).get("workspace_artifacts")
        if document["status"] == "succeeded" and post_validate is not None:
            _apply_post_validation(document, output, delivery, post_validate)
        if document['status'] not in ('timed_out', 'cancelled') or (deadline is None and document['returncode'] is None):
            active()
    except _NativeWallExpired as error:
        document.update(status="timed_out", error=str(error))
        _record_pre_launch_stage_timing(document, output, mode, error_kind=type(error).__name__)
    except (OSError, ValueError) as error:
        # A provider completion followed by an unreadable audit or result is indeterminate.
        uncertain = invocation_entered and document.get("status") == "succeeded"
        document.update(status="unknown" if uncertain else "failed", error=str(error))
        if not uncertain:
            _record_pre_launch_stage_timing(document, output, mode, error_kind=type(error).__name__)
    except BaseException as error:
        # The native owner reports a confirmed cancellation. An interruption escaping its call leaves the effect unknown.
        if isinstance(error, KeyboardInterrupt) and (not invocation_entered or document['status'] != 'running'):
            document.update(status="cancelled", error="Agent preparation or invocation interrupted")
            _record_pre_launch_stage_timing(document, output, mode)
        else:
            escaping = error
            document.update(status='unknown' if invocation_entered else 'failed', error=f'{type(error).__name__}: {error}')
            raise
    finally:
        if not invocation_entered:
            document.pop('invocation_entered', None)
        try:
            if record_lifecycle and not (output / 'process-cleanup.json').exists():
                descendants = processes.reap_children()
                cleanup = {'schema_version': 1, 'kind': 'composition-preparation-cleanup',
                           'owner': processes.identity(os.getpid()), 'descendants': descendants,
                           'remaining_children': Path(f'/proc/{os.getpid()}/task/{os.getpid()}/children').read_text().split()}
                _publish_session_packet(output.with_name(run_id + '.preparation-cleanup'), {'record.json': agent_sources.encode(cleanup)})
        except BaseException as error:
            cleanup_error = f'Original preparation cleanup is unconfirmed: {type(error).__name__}: {error}'
            previous_error = document.get('error')
            document.update(status='unknown', error=f'{previous_error}\n{cleanup_error}' if previous_error else cleanup_error)
            if escaping is not None:
                escaping.add_note(cleanup_error)
            elif not isinstance(error, OSError | ValueError):
                escaping = error
                raise
        finally:
            with _preserve_escaping_error(escaping, 'Could not store original Agent outcome'):
                document["finished"] = now()
                _store(state, document)
    return document


def record_interrupted_attempt(state: State, project: str, attempt: str, input_digest: str) -> None:
    """Close an orphaned writer only after its supervisor has confirmed process cleanup."""
    record = agent_sources.record(state, project, attempt)
    if (record.get("status") != "running" or record.get("input_digest") != input_digest
            or record.get("policy", {}).get("mode") != "workspace-task-mcp"):
        raise ValueError("Interrupted attempt differs from reserved workspace writer")
    record.update(status="failed", error="Writer interrupted after dispatch", finished=now())
    _store(state, record)


def runs(state: State, project_id: str) -> list[dict]:
    state.project(project_id)
    with state.connect() as db:
        return [json.loads(row[0]) for row in db.execute(
            "SELECT document FROM agent_runs WHERE project=? ORDER BY rowid DESC LIMIT 100", (project_id,))]





def confirm_original_input(prepared, *, active=lambda: None):
    """Synchronize and recheck an already verified complete Agent input."""
    root = Path(prepared['path'])
    _, files, _ = inventory_tree(root, label='Agent input', max_directories=1000, max_depth=48)
    for name, details in files.items():
        active()
        path = root / name
        raw = agent_sources.artifact(path.parent, path.name, agent_sources.PACKET_BYTES, confirm_durable=True)
        if hashlib.sha256(raw).hexdigest() != details['sha256']:
            raise ValueError('Agent input changed during original durable confirmation')
    active()
    if workflow_definitions.inspect_input(root, material=True) != prepared:
        raise ValueError('Complete Agent input changed during durable confirmation')


def confirm_original_result(state, observed, *, active):
    """Confirm the exact original files before issuing a dependent durable decision."""
    saved = {name: value for name, value in observed['input'].items() if name != 'available'}
    confirm_original_input(saved, active=active)
    run_id = observed['run']['id']
    storage = state.root / 'runs'
    active()
    prompt = agent_sources.artifact(storage / (run_id + '.protocol'), 'prompt.txt',
                                     saved['request']['prompt_bytes'], confirm_durable=True)
    if prompt != saved['prompt'].encode('utf-8'):
        raise agent_sources.ArtifactIdentityError('Original invocation prompt changed during durable confirmation')
    active()
    result = observed['result']
    raw = agent_sources.artifact(storage / run_id, 'result.json', result['bytes'], confirm_durable=True)
    if hashlib.sha256(raw).hexdigest() != result['sha256']:
        raise agent_sources.ArtifactIdentityError('Original Agent result changed during durable confirmation')
    active()


def _process_start_binding(run, request):
    return {'run_id': run['id'], 'project': run['project'], 'project_revision': run['project_revision'],
            'input_digest': run['input_digest'], 'instance': request['instance'],
            'preview_sha256': request['preview_sha256'], 'prompt_sha256': request['prompt_sha256']}


def _observe_process_start(run, saved_input, prompt):
    if _PROCESS_START_FIELDS.isdisjoint(run):
        return {'available': False, 'state': 'not_recorded', 'error': 'No historical direct-child start was recorded'}
    if not _PROCESS_START_FIELDS.issubset(run):
        return {'available': False, 'state': 'missing', 'error': 'Historical direct-child start receipt is incomplete'}
    try:
        receipt, digest = run['process_start_receipt'], run['process_start_sha256']
        if (not isinstance(receipt, dict) or receipt.keys() != {'binding', 'observation'}
                or not isinstance(receipt['binding'], dict) or not isinstance(receipt['observation'], dict)):
            raise ValueError('Invalid historical direct-child start receipt')
        contracts.validate(digest, contracts.COMPOSITION_INPUT['$defs']['digest'], 'Process start receipt SHA256')
        if agent_sources.sha(receipt) != digest:
            raise agent_sources.ArtifactIdentityError('Historical direct-child start receipt differs from its recorded SHA256')
        for name, evidence in (('input', saved_input), ('prompt', prompt)):
            if not evidence['available']:
                return {'available': False, 'state': evidence['state'],
                        'error': f'Cannot verify process start against original {name}: {evidence["error"]}'}
        request = saved_input['request']
        policy = run.get('policy')
        if (run.get('formal_execution_authorized') is not False or not isinstance(policy, dict)
                or policy.get('mode') != 'text-only' or request['input_origin'] != 'workflow-port'
                or type(run.get('project_revision')) is not int or not isinstance(run.get('finished'), str)
                or run.get('status') not in ('succeeded', 'failed', 'timed_out', 'cancelled')):
            raise ValueError('Historical direct-child start requires an original terminal text-only graph leaf')
        recorded = receipt['binding']
        expected = _process_start_binding(run, request)
        if recorded.keys() != expected.keys() or any(type(recorded[key]) is not type(value)
                                                      for key, value in expected.items()):
            raise ValueError('Invalid historical direct-child start binding')
        if recorded != expected:
            raise agent_sources.ArtifactIdentityError('Historical direct-child start differs from its original run or frozen input')
        observation = receipt['observation']
        if (observation.keys() == {'state', 'error'} and observation['state'] in ('missing', 'unknown', 'invalid')
                and isinstance(observation['error'], str)):
            return {'available': False, **observation}
        process = observation.get('process')
        if (observation.keys() != {'process'} or not isinstance(process, dict) or not _process_identity(process)
                or str(uuid.UUID(process['boot_id'])) != process['boot_id']):
            raise ValueError('Invalid historical direct-child process identity')
    except (ValueError, RecursionError) as error:
        return {'available': False, **agent_sources.observation_failure(error)}
    return {'available': True, 'state': 'available', 'kind': 'historical-direct-child-start',
            'process': process, 'receipt_sha256': digest}


def _valid_unsigned_pre_launch(recorded: dict[str, Any], document: dict[str, Any], run_dir: Path) -> bool:
    stages = recorded["stages"]
    sidecar = run_dir / "stage-timing.json"
    post_launch_stages = ("first_model_event", "last_successful_read", "last_output", "structured_result")
    return (
        not stages["startup"]["process_launched"]
        and recorded["timing_source"] == "pre_launch"
        and recorded["stage_durations_available"] is False
        and all(stages[name] is None for name in post_launch_stages)
        and not run_dir.is_symlink()
        and not sidecar.exists()
        and not sidecar.is_symlink()
        and document.get("returncode") is None
        and document.get("output") is None
        and document.get("result") is None
        and document.get("result_sha256") is None
        and document.get("status") != "succeeded"
    )


def _observe_stage_timing(document: dict[str, Any], storage: Path, run_id: str) -> dict[str, Any]:
    has_inline = "stage_timing" in document
    has_digest = "stage_timing_sha256" in document
    if not has_inline and not has_digest:
        return {"available": False, "state": "not_recorded", "error": "No original stage timing was recorded"}
    try:
        if has_digest:
            digest = document["stage_timing_sha256"]
            contracts.validate(digest, contracts.COMPOSITION_INPUT["$defs"]["digest"], "Stage timing SHA256")
            raw = agent_sources.artifact(storage / run_id, "stage-timing.json", agent_sources.PACKET_BYTES)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise agent_sources.ArtifactIdentityError("Stage timing differs from its original run SHA256")
            parsed = agents.validate_stage_timing(
                parse_json(raw.decode("utf-8"), "Agent stage timing", finite=True, bounded=True)
            )
            if has_inline and agent_sources.encode(document["stage_timing"]) != agent_sources.encode(parsed):
                raise agent_sources.ArtifactIdentityError(
                    "Recorded stage timing differs from its original run artifact"
                )
            return {**parsed, "available": True, "state": "available", "sha256": digest, "bytes": len(raw)}
        inline = document["stage_timing"]
        if (
            isinstance(inline, dict)
            and inline.get("available") is False
            and inline.get("state") == "write_failed"
            and isinstance(inline.get("error"), str)
        ):
            return {"available": False, "state": "write_failed", "error": inline["error"]}
        recorded = agents.validate_stage_timing(inline)
        if not _valid_unsigned_pre_launch(recorded, document, storage / run_id):
            raise ValueError("Run stage timing lacks its verified artifact SHA256")
        return {**recorded, "available": True, "state": "pre_launch"}
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        return {"available": False, **agent_sources.observation_failure(error)}


def _observe_telemetry(run: dict, storage: Path, run_id: str) -> dict | None:
    protocol = storage / (run_id + ".protocol")
    if {"telemetry", "telemetry_sha256"}.isdisjoint(run) and not os.path.lexists(protocol / "telemetry.json"):
        return None
    try:
        raw = agent_sources.artifact(protocol, "telemetry.json", 65_536)
        receipt = run["telemetry"]
        if hashlib.sha256(raw).hexdigest() != run["telemetry_sha256"] or agent_sources.encode(receipt) != raw:
            raise agent_sources.ArtifactIdentityError("Adapter telemetry differs from the original receipt")
        if receipt["termination_reason"] not in get_args(TerminationReason):
            raise ValueError("Unknown adapter termination reason")
        stamp = receipt["monotonic_seconds"]
        if type(stamp) is not float or not math.isfinite(stamp) or stamp < 0:
            raise ValueError("Invalid monotonic time in adapter telemetry")
        source = run["binding"]["tool"]
        # Offline readback uses the registered decoder without constructing a live binding.
        adapter = agent_backends._BACKENDS[components.COMPONENTS[source]["implementation"]]
        current, metrics = adapter.decode_telemetry(storage / run_id, receipt["termination_reason"], stamp, source=source)
        decoded = asdict(current)
        if (metrics.primary_model_checked and receipt.get("observed_model_id") == metrics.primary_model_id
                and (current.observed_model_id is None or metrics.primary_model_id is None)):
            # A sealed provider record may have reported just the primary field
            # before conflicts were detected. Verify it against the same native bytes.
            if metrics.primary_model_id is not None:
                decoded["observed_model_id"] = metrics.primary_model_id
            elif "observed_model_id" in receipt:
                decoded["observed_model_id"] = None
        if metrics.failed_turn and receipt.get("usage") == asdict(TokenUsage()) and receipt.get("total_tokens") is None:
            # Earlier decoders sealed no counters for a failed turn. Preserve that exact
            # envelope while deriving any usable counters from the authenticated bytes.
            decoded.update(usage=asdict(TokenUsage()), total_tokens=None)
        if agent_sources.encode(decoded) != raw:
            raise agent_sources.ArtifactIdentityError("Provider telemetry differs from the original attempt or source")
        observation = {"available": current.evidence_state == "observed", **receipt,
                       "observed_model_id": current.observed_model_id}
        if observation["available"]:
            try:
                observation["normalized_tokens"] = metrics.normalized_tokens()
            except ValueError as error:
                observation.update(available=False, normalization_error=str(error))
        return observation
    except (OSError, KeyError, ValueError, TypeError, RecursionError) as error:
        return {"available": False, **agent_sources.observation_failure(error)}


def inspect_run(state: State, project_id: str, run_id: str, *, max_result_bytes: int = 8_388_608) -> dict:
    """Observe original composition material without current admission or redispatch."""
    contracts.validate(run_id, {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"}, "Run ID")
    contracts.validate(max_result_bytes, {"type": "integer", "minimum": 1}, "Result byte limit")
    document = agent_sources.record(state, project_id, run_id)
    if document.get("kind") != "composition-agent-run":
        raise ValueError("Select an original composition agent run")
    storage = state.root / "runs"
    run = {name: value for name, value in document.items()
           if name not in _PROCESS_START_FIELDS and name not in ("native_usage", "telemetry", "telemetry_sha256")}
    observed = {"schema_version": 1, "kind": "composition-run-observation", "run": run,
                "formal_execution_authorized": False}
    request = document.get("input_request")
    prepared: dict[str, Any] | None = None
    try:
        prepared = workflow_definitions.inspect_input(storage / (run_id + ".input"), material=True,
                                                      expected_digest=document.get("input_digest"),
                                                      expected_owner=document.get("inventory_root"))
        if (("inventory_root" in prepared) != (document.get("inventory_root") is not None)
                or prepared["digest"] != document.get("input_digest")
                or agent_sources.encode(prepared["request"]) != agent_sources.encode(request)
                or prepared["request"]["prompt_sha256"] != document.get("prompt_sha256")):
            raise agent_sources.ArtifactIdentityError("Saved input differs from the original run input identity")
        leaf = next(item for item in prepared['composition']['instances']
                    if item['path'] == prepared['request']['instance'])
        switch_ok = (
            document.get('provider_switch_authorized') is True
            and isinstance(document.get('backend_reason'), str)
            and bool(document['backend_reason'].strip())
        )
        _validate_leaf_minimum(leaf, document.get('binding'), switch_ok)
        observed["input"] = {"available": True, **prepared}
    except workflow_definitions.InputDigestMismatch as error:
        observed["input"] = {"available": False, "state": "mismatch", "error": str(error)}
    except (OSError, ValueError, RecursionError) as error:
        observed["input"] = {"available": False, **agent_sources.observation_failure(error)}
    try:
        contracts.validate(request, contracts.COMPOSITION_INPUT, "Original input request")
        if not isinstance(request, dict):
            raise RuntimeError("Validated original input request must be a mapping")
        raw = agent_sources.artifact(storage / (run_id + ".protocol"), "prompt.txt", request["prompt_bytes"])
        digest = hashlib.sha256(raw).hexdigest()
        if (len(raw) != request["prompt_bytes"] or digest != request["prompt_sha256"]
                or digest != document.get("prompt_sha256")):
            raise agent_sources.ArtifactIdentityError("Original invocation prompt differs from its recorded identity")
        if prepared is not None and observed["input"]["available"] and raw != prepared["prompt"].encode("utf-8"):
            raise agent_sources.ArtifactIdentityError("Original invocation prompt differs from the frozen input")
        observed["prompt"] = {"available": True, "bytes": len(raw), "sha256": digest,
                              "input_compared": observed["input"]["available"]}
    except (OSError, ValueError, RecursionError) as error:
        observed["prompt"] = {"available": False, **agent_sources.observation_failure(error)}
    observed['process_start'] = _observe_process_start(document, observed['input'], observed['prompt'])
    observed['stage_timing'] = _observe_stage_timing(document, storage, run_id)
    if document.get("result_sha256") is None:
        observed["result"] = {"available": False, "state": "not_recorded",
                              "error": "No original structured result identity was recorded"}
    else:
        try:
            raw = agent_sources.artifact(storage / run_id, "result.json", max_result_bytes)
            digest = hashlib.sha256(raw).hexdigest()
            if digest != document["result_sha256"]:
                raise agent_sources.ArtifactIdentityError("Structured result differs from its original run SHA256")
            observed["result"] = {"available": True, "bytes": len(raw), "sha256": digest,
                                  "document": parse_json(raw.decode("utf-8"), "Agent result", finite=True, bounded=True)}
        except (OSError, ValueError, RecursionError) as error:
            observed["result"] = {"available": False, **agent_sources.observation_failure(error)}
    telemetry = _observe_telemetry(document, storage, run_id)
    if telemetry is not None:
        observed["telemetry"] = telemetry
        if "attempt_id" in telemetry:
            run.update(telemetry=document["telemetry"], telemetry_sha256=document["telemetry_sha256"])
    if "native_usage" in document:
        usage = document["native_usage"]
        try:
            if not isinstance(usage, dict) or type(usage.get("available")) is not bool:
                raise ValueError("Invalid original native usage observation")
            if "source_sha256" in usage:
                adapter = agent_backends.for_binding(document["binding"])
                current = adapter.native_usage(storage / (run_id + ".protocol"), document["policy"]["mode"],
                                               expected_sha256=usage["source_sha256"])
                if agent_sources.encode(current) != agent_sources.encode(usage):
                    raise agent_sources.ArtifactIdentityError("Native usage differs from the original recorded observation")
            elif usage["available"] or "sdk_tokens" in usage:
                raise ValueError("Original native usage has no source identity")
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            usage = {"available": False, **agent_sources.observation_failure(error)}
        observed["native_usage"] = usage
    return observed


def output(state: State, project_id: str, run_id: str, *, native_history: bool = False,
           offset: int = 0, limit: int = 65_536, revision: str | None = None) -> dict:
    document = agent_sources.record(state, project_id, run_id)
    if document.get('kind') == 'native-agent-run':
        document = _observe_session_run(state, document)
    streams = {}
    for name in ("stdout", "stderr"):
        path = state.root / "runs" / run_id / f"{name}.txt"
        if not path.exists():
            streams[name] = {"available": False, "text": "", "truncated": False}
            continue
        with path.open("rb") as source:
            content = source.read(65537)
        streams[name] = {"available": True, "text": content[:65536].decode("utf-8", errors="replace"), "truncated": len(content) > 65536}
    result = {"id": run_id, "status": document["status"], "streams": streams}
    if document.get('kind') == 'native-agent-run':
        result['result'] = {'available': False, 'reason': 'No complete original result identity was recorded'}
        if document.get('result_sha256') is not None:
            try:
                request = agent_sources.packet(agent_sources.turn_folder(state, run_id), 'request.json')
                name = 'result.json' if request['schema'] is not None else 'result.txt'
                raw = agent_sources.artifact(state.root / 'runs' / run_id, name, 8_388_608)
                if hashlib.sha256(raw).hexdigest() != document['result_sha256']:
                    raise ValueError('Final message differs from its original result SHA256')
                result['result'] = {'available': True, 'text': raw.decode('utf-8'), 'bytes': len(raw),
                                    'sha256': document['result_sha256']}
            except (OSError, ValueError) as error:
                result['result']['reason'] = str(error)
    if native_history:
        contracts.validate(offset, {"type": "integer", "minimum": 0, "maximum": 2**63 - 1}, "History byte offset")
        contracts.validate(limit, {"type": "integer", "minimum": 4, "maximum": 65_536}, "History byte limit")
        contracts.validate(revision, {"type": ["null", "string"], "pattern": "^[0-9a-f]{64}$"}, "History revision")
        if offset and revision is None:
            raise ValueError("History pages after offset 0 require the observed revision")
        native_owner = document
        continuation = document.get("continuation", {})
        if continuation.get("kind") == "resume":
            source_id = continuation["source_run"]
            with state.connect() as db:
                row = db.execute("SELECT document FROM agent_runs WHERE project=? AND id=?", (project_id, source_id)).fetchone()
            if row is None:
                raise ValueError("Continuation archive source is missing from this project")
            native_owner = json.loads(row[0])
            if (native_owner["id"] != source_id or native_owner.get("continuation", {}).get("kind") != "source"
                    or native_owner["continuation"].get("native") != continuation["source"]
                    or native_owner["binding"] != document["binding"]):
                raise ValueError("Continuation archive lineage differs from its original source")
            result["continuation"] = {"source_run": source_id, "state": continuation["state"],
                                      "native": continuation.get("native")}
        owner_id = native_owner["id"]
        adapter = agent_backends.for_binding(native_owner["binding"], {})
        result["native_history"] = adapter.archived_history(state.root / "runs" / (owner_id + ".protocol"),
            cwd=state.root / "runs" / (owner_id + ".cwd"), offset=offset, limit=limit, revision=revision)
        if continuation.get("kind") == "resume":
            result["native_history"]["source_run"] = owner_id
    return result


# Ordinary native sessions live in the original run store. Provider state is
# private to one root; immutable input/attempt/final packets are owned here.
class ObservationLimitError(ValueError):
    """A session has more recorded turns than can be observed together."""


class SessionRejected(ValueError):
    """This turn's admission ended before reserving or launching native work."""

    def __init__(self, message, intent_id):
        super().__init__(message)
        self.intent_id = intent_id










def _publish_session_packet(destination, values):
    if any(len(raw) > agent_sources.PACKET_BYTES for raw in values.values()):
        raise ValueError(f'Complete encoded session packet exceeds {agent_sources.PACKET_BYTES} bytes')
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = Path(tempfile.mkdtemp(prefix='.session-', dir=destination.parent))
    try:
        for name, raw in values.items():
            path = staged / name
            with path.open('xb') as stream:
                os.chmod(path, 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        agent_sources.sync_directory_chain(staged)
        publish_directory(staged, destination)
        for name, raw in values.items():
            if agent_sources.artifact(destination, name, len(raw), confirm_durable=True) != raw:
                raise ValueError('Session packet changed after durable publication')
    finally:
        if staged.exists():
            shutil.rmtree(staged)










def _session_request(folder, document):
    request = agent_sources.packet(folder, 'request.json')
    if (not isinstance(request, dict) or agent_sources.sha(request) != document.get('request_sha256')
            or request.get('run_id') != document['id']
            or any(request.get(key) != document.get(key) for key in ('project', 'session', 'submitted'))):
        raise ValueError('Session run differs from its original immutable request')
    return request


def _store_session_final(state, folder, document, escaping=None):
    with _preserve_escaping_error(escaping, 'Could not persist original session outcome'):
        document['finished'] = now()
        _publish_session_packet(folder / 'final', {'record.json': agent_sources.encode(document)})
        _store(state, document)


def _observe_session_run(state, document, *, full_preview=False):
    return _session_outcome(state, document, full_preview=full_preview)[0]


def _session_outcome(state, document, *, full_preview=False, request=None):
    folder = agent_sources.turn_folder(state, document['id'])
    if request is None:
        request = _session_request(folder, document)
    stop_request = None
    if (folder / 'stop').exists():
        stop_request = agent_sources.packet(folder / 'stop')
        if (not isinstance(stop_request, dict) or stop_request.get('run_id') != document['id']
                or stop_request.get('project') != document['project']
                or stop_request.get('session') != document['session']['id']
                or stop_request.get('request_sha256') != document['request_sha256']):
            raise ValueError('Saved stop request differs from its original turn')
    active_notice = {}
    if 'active_fixed_check' in request['submitted']:
        from ergora.agents import active_fixed_check as active
        active_notice = {'active_fixed_check': active.receipt(state, document, request, folder)}
    if (folder / 'final').exists():
        try:
            final = agent_sources.packet(folder / 'final', confirm_durable=True)
        except (OSError, ValueError) as error:
            unavailable = dict(document, status='unknown', execution_stopped=False, stop_request=stop_request,
                               error='Final packet durability is unconfirmed: ' + str(error))
            suggestion = _correction_observation(state, request, unavailable, include_preview=full_preview)
            return {**unavailable, **active_notice, **({'correction_suggestion': suggestion} if suggestion is not None else {})}, False
        if (not isinstance(final, dict) or any(final.get(key) != document[key]
                for key in ('request_sha256', 'id', 'project', 'session', 'submitted'))
                or final.get('status') not in ('succeeded', 'failed', 'cancelled', 'timed_out', 'unknown')
                or not isinstance(final.get('finished'), str) or type(final.get('execution_stopped')) is not bool):
            raise ValueError('Session final differs from the selected request')
        if final.get('status') == 'succeeded':
            raw = agent_sources.artifact(state.root / 'runs' / document['id'],
                            'result.json' if request['schema'] is not None else 'result.txt', 8_388_608)
            if hashlib.sha256(raw).hexdigest() != final.get('result_sha256'):
                raise ValueError('Session result differs from its original complete bytes')
        suggestion = _correction_observation(state, request, final, include_preview=full_preview)
        return {**final, 'stop_request': stop_request, **active_notice,
                **({'correction_suggestion': suggestion} if suggestion is not None else {})}, True
    observed = dict(document, status='unknown', execution_stopped=False, stop_request=stop_request)
    try:
        owner = agent_sources.packet(folder / 'owner')
        if owner['request_sha256'] == document['request_sha256'] and processes.identity(owner['identity']['pid']) == owner['identity']:
            observed['status'] = 'running'
            observed['owner'] = owner['identity']
    except (FileNotFoundError, ProcessLookupError, KeyError, TypeError, ValueError):
        pass
    suggestion = _correction_observation(state, request, observed, include_preview=full_preview)
    return {**observed, **active_notice, **({'correction_suggestion': suggestion} if suggestion is not None else {})}, False


def _correction_observation(state, request, document, *, include_preview=False):
    """Only project already-issued learning material; reads never complete it."""
    reference = request.get('correction_suggestion')
    if reference is None:
        try:
            policy = _read_session_context(state, document).get('correction_suggestions')
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if policy is None:
            return None
        return {'enabled': policy['enabled'], 'available': False, 'status': 'unavailable', 'preview': None,
                'can_apply': False, 'proposal_id': None,
                'reason': 'Complete correction material could not fit this original turn; manual workflow remains available'}
    base = {**reference, 'preview': None, 'can_apply': False}
    if not reference.get('available') or not reference.get('proposal_id'):
        return {**base, 'status': 'unavailable'}
    if document.get('status') != 'succeeded' or document.get('execution_stopped') is not True:
        return {**base, 'available': False, 'status': 'unknown',
                'reason': 'Observe the original native outcome and cleanup; no learning work is redispatched'}
    try:
        observed = document_corrections.inspect_proposal(state, request['project'], reference['proposal_id'], include_preview=include_preview)
        return {**base, **observed,
                'available': observed['status'] not in ('unavailable', 'unknown', 'prepared')}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {**base, 'available': False, 'status': 'unavailable', 'reason': str(error)}


def _correction_policy(project, binding, template):
    enabled = project.get('correction_suggestions_enabled', True) is True
    policy = {'enabled': enabled, 'available': enabled, 'reason': None, 'target': 'AGENTS.md'}
    if not enabled:
        policy.update(available=False, reason='Default project correction suggestions are disabled')
    elif template is not None:
        policy.update(available=False, reason='Structured template results retain their original contract; use the manual document workflow')
    else:
        try:
            components.validate_agent_minimum(binding, {'model': 'gpt-6.1-sol', 'reasoning_effort': 'high'})
        except ValueError as error:
            policy.update(available=False, reason='Document-proposal model minimum is unavailable: ' + str(error))
    return policy


def _read_session_context(state, root):
    folder = agent_sources.session_folder(state, root['session']['id']) / 'context'
    if inventory_tree(folder)[0] != root['context_digest']:
        raise ValueError('Frozen session context or resources changed')
    return agent_sources.packet(folder, 'context.json')


class _SessionAuthorityRevoked(ValueError):
    """The verified native session's original role authority generation changed."""


def _validate_session_authority(state, context, *, project=None, verify_executable=True):
    if project is None:
        project = state.project(context['project'])
    elif project['id'] != context['project']:
        raise ValueError('Native session belongs to another project')
    repo = Path(project['repo'])
    details = repo.stat(follow_symlinks=False)
    current_revision = projects.native_authority_revision(project, context['role'])
    expected_revision = context.get('authority_revision', context['project_revision'])
    changed = 'Project authority revision or repository identity changed; start a new session'
    if (project['repo'] != context['repo'] or is_link(repo) or [details.st_dev, details.st_ino] != context['repo_identity']
            or type(expected_revision) is not int or not 1 <= expected_revision <= current_revision):
        raise ValueError(changed)
    if current_revision > expected_revision:
        raise _SessionAuthorityRevoked(changed)
    requested = projects.effective_configuration(project)['layers'][context['role']]['binding']
    if requested != context['requested_binding']:
        raise ValueError('Current role binding differs from the frozen session')
    agents.validate_binding(context['role'], context['binding'])
    components.validate_agent_minimum(context['binding'], context.get('invocation_minimum'))
    agent_backends.for_binding(context['binding']).validate_session_configuration(
        context['inference'], repo, verify_executable=verify_executable)
    home = Path(context['native_home'])
    details = home.stat(follow_symlinks=False)
    if is_link(home) or [details.st_dev, details.st_ino] != context['native_home_identity']:
        raise ValueError('Native session home identity changed')
    return project


def _session_turns(state, project, ident):
    agent_sources.session_id(ident)
    with state.connect() as db:
        rows = db.execute("SELECT document FROM agent_runs WHERE project=? AND json_extract(document,'$.session.id')=? ORDER BY rowid LIMIT ?",
                          (project, ident, _MAX_SESSION_TURNS + 1)).fetchall()
    if not rows:
        raise agent_sources.RunNotFound('Unknown session in this project')
    if len(rows) > _MAX_SESSION_TURNS:
        raise ObservationLimitError(f'Session exceeds the {_MAX_SESSION_TURNS}-turn observation limit')
    turns = [_observe_session_run(state, parse_json(row[0], 'Session run', finite=True, bounded=True)) for row in rows]
    previous = None
    for ordinal, turn in enumerate(turns):
        if (turn['session'] != {'id': ident, 'parent_run': previous, 'ordinal': ordinal}
                or turn['project'] != project):
            raise ValueError('Session records do not form one complete parent chain')
        previous = turn['id']
    return turns


def _session_summary(state, project, ident, turns, *, verify_executable=True):
    root, latest = turns[0], turns[-1]
    context = _read_session_context(state, root)
    reason = None
    if latest.get('status') in ('unknown', 'reserved', 'running'):
        reason = latest.get('error') or 'The original turn has no confirmed final outcome; observe its saved intent'
    elif latest.get('execution_stopped') is not True:
        reason = 'The latest turn has no confirmed process cleanup; observe the original operation'
    elif not latest.get('native_session', {}).get('id'):
        reason = 'The stopped turn has no saved native session UUID; start a new session explicitly'
    elif len(turns) >= _MAX_SESSION_TURNS:
        reason = f'This session reached its {_MAX_SESSION_TURNS}-turn limit; start a new session explicitly'
    else:
        try:
            scope = {} if verify_executable else {'verify_executable': False}
            _validate_session_authority(state, context, **scope)
        except (OSError, ValueError) as error:
            reason = str(error)
    return {'id': ident, 'birth_intent': root['submitted']['intent_id'], 'project': project, 'repo': context['repo'], 'role': context['role'],
            'binding': context['binding'], 'mode': 'native', 'sandbox': context['sandbox'],
            'latest_run': latest['id'], 'status': latest['status'], 'can_continue': reason is None, 'reason': reason}


def sessions(state: State, project_id: str, *, after: int = 0, limit: int = 20, intent_id: str | None = None) -> dict:
    state.project(project_id)
    contracts.validate(after, {'type': 'integer', 'minimum': 0}, 'Session offset')
    contracts.validate(limit, {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'Session limit')
    predicate, parameters = '', [project_id]
    if intent_id is not None:
        agent_sources.session_id(intent_id, 'Birth intent')
        predicate = " AND json_extract(document,'$.submitted.intent_id')=?"
        parameters.append(intent_id)
    with state.connect() as db:
        rows = db.execute("SELECT id FROM agent_runs WHERE project=? AND json_extract(document,'$.session.id')=id" +
                          predicate + " ORDER BY rowid DESC LIMIT ? OFFSET ?", (*parameters, limit + 1, after)).fetchall()
    return {'sessions': [_session_summary(state, project_id, row[0], _session_turns(state, project_id, row[0])) for row in rows[:limit]],
            'next_after': after + limit if len(rows) > limit else None}


def inspect_session(state: State, project_id: str, session_id: str, *, after: int = 0, limit: int = 20,
                    verify_executable: bool = True) -> dict:
    """Read the original session. Executable digests may be omitted for a non-launch advisory."""
    contracts.validate(after, {'type': 'integer', 'minimum': 0}, 'Turn offset')
    contracts.validate(limit, {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'Turn limit')
    turns = _session_turns(state, project_id, session_id)
    return {**_session_summary(state, project_id, session_id, turns, verify_executable=verify_executable),
            'turns': turns[after:after + limit],
            'next_after': after + limit if len(turns) > after + limit else None}


def _session_prompt(prompt, timeout):
    contracts.validate(prompt, {'type': 'string', 'pattern': r'\S', 'maxLength': 1_000_000}, 'Session prompt')
    if '\0' in prompt or len(prompt.encode('utf-8')) > 1_000_000:
        raise ValueError('Session prompt requires UTF-8 text without NUL, at most 1 MB')
    contracts.validate(timeout, {'type': 'integer', 'minimum': 1, 'maximum': 3600}, 'Turn timeout')


def _start_session(state, project_id, role, prompt, timeout, skill_names, recall, template,
                   intent, revision, codex_config, active_fixed_check=None):
    try:
        agent_sources.session_id(intent, 'Session intent')
        _session_prompt(prompt, timeout)
        if sys.platform != 'linux':
            raise ValueError('Persistent native sessions require Linux/WSL2')
    except ValueError as error:
        raise SessionRejected(str(error), intent) from error
    ident = uuid.uuid5(uuid.NAMESPACE_URL, 'ergora:native-session:' + project_id + ':' + intent).hex
    submitted = {'role': role, 'prompt': prompt, 'timeout': timeout, 'skills': skill_names or [], 'recall': recall,
                 'template': template, 'expected_revision': revision,
                 'codex_config': str(codex_config) if codex_config is not None else None, 'intent_id': intent}
    if active_fixed_check is not None:
        submitted['active_fixed_check'] = active_fixed_check
    existing = agent_sources.find_run(state, project_id, ident)
    if existing is not None:
        if existing['submitted'] != submitted:
            raise ValueError('Session intent was already consumed by a different request')
        return _observe_session_run(state, existing)
    state.root.joinpath('runs').mkdir(exist_ok=True, mode=0o700)
    with file_lock(state.root / 'runs' / (ident + '.session.lock'), blocking=False) as lock:
        if agent_sources.find_run(state, project_id, ident) is not None:
            return _start_session(state, project_id, role, prompt, timeout, skill_names, recall, template, intent,
                                  revision, codex_config, active_fixed_check)
        project = state.project(project_id)
        if revision != project['revision']:
            raise SessionRejected('Session start requires the current project revision', intent)
        clock = budget_clock.authorize(timeout)
        folder = agent_sources.session_folder(state, ident)
        folder.mkdir(mode=0o700)
        home = folder / 'native-home'
        home.mkdir(mode=0o700)
        staged = Path(tempfile.mkdtemp(prefix='.context-', dir=folder))
        try:
            full_prompt, schema, context, _ = _prepare_role(state, project_id, role, prompt, timeout, skill_names, recall, template,
                                                          freeze=(staged, folder / 'context'))
            if context['project_revision'] != revision or state.project(project_id)['revision'] != revision:
                raise ValueError('Project changed during session preparation; no native effect was started')
            adapter = agent_backends.for_binding(context['binding'], {'codex': {'config': codex_config, 'role': role}})
            inference = adapter.session_configuration(Path(project['repo']))
            if active_fixed_check is not None:
                from ergora.agents import active_fixed_check as active
                active.command(inference)
            requested = context['binding']
            context.update(binding=inference['binding'], requested_binding=requested, inference=inference,
                           repo=project['repo'], repo_identity=agent_sources.directory_identity(Path(project['repo'])),
                           native_home=str(home), native_home_identity=agent_sources.directory_identity(home), grant=None,
                           sandbox=inference['sandbox'], authority_revision=projects.native_authority_revision(project, role))
            policy = _correction_policy(project, inference['binding'], template)
            if policy is not None:
                context['correction_suggestions'] = policy
            context_file = staged / 'context.json'
            try:
                context_file.write_bytes(agent_sources.encode(context))
                inventory_tree(staged)
            except ValueError:
                if 'correction_suggestions' not in context:
                    raise
                # Optional policy must not reduce the original native material
                # range. Absence is observed as unavailable, never backfilled.
                context.pop('correction_suggestions')
                context_file.write_bytes(agent_sources.encode(context))
                inventory_tree(staged)
            # Verify the whole frozen package before publishing any context.
            digest = inventory_tree(staged)[0]
            for path in staged.rglob('*'):
                if path.is_file():
                    with path.open('rb') as stream:
                        os.fsync(stream.fileno())
            for path in sorted((p for p in staged.rglob('*') if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                agent_sources.sync_directory_chain(path)
            agent_sources.sync_directory_chain(staged)
            publish_directory(staged, folder / 'context')
            agent_sources.sync_directory_chain(folder / 'context')
            if inventory_tree(folder / 'context')[0] != digest:
                raise ValueError('Session context changed during publication')
        except (OSError, ValueError) as error:
            raise SessionRejected(str(error), intent) from error
        finally:
            if staged.exists():
                shutil.rmtree(staged)
        # No admission-rejected classification is allowed beyond this point:
        # reservation/attempt failures and lost replies observe the original slot.
        return _reserve_session_turn(state, project_id, ident, None, ident, 0, prompt, timeout, clock,
                                     context, digest, submitted, lock)




def continuation_run_id(session_id: str, intent_id: str) -> str:
    agent_sources.session_id(session_id)
    agent_sources.session_id(intent_id, 'Turn intent')
    return uuid.uuid5(uuid.NAMESPACE_URL, 'ergora:native-turn:' + session_id + ':' + intent_id).hex


def prepare_campaign_recipient(state: State, project_id: str, revision: int, declaration: dict) -> dict:
    """Freeze the exact existing native Codex session and Linux executable before Campaign start."""
    session, parent = declaration['session_id'], declaration['parent_run_id']
    _session_prompt(declaration['prompt'], declaration['timeout_seconds'])
    turns = _session_turns(state, project_id, session)
    latest = turns[-1]
    native_id = latest.get('native_session', {}).get('id')
    if (latest['id'] != parent or latest.get('execution_stopped') is not True or not native_id
            or latest.get('status') in ('unknown', 'reserved', 'running')):
        raise ValueError('Campaign recipient must select the original latest stopped native turn')
    context = _read_session_context(state, turns[0])
    adapter = agent_backends.for_binding(context['binding'])
    if _validate_session_authority(state, context)['revision'] != revision:
        raise ValueError('Campaign requires a persistent Codex recipient from the approved project revision')
    if (continuation_receipt(state, project_id, session, parent, declaration['intent_id'])['dispatch'] != 'unrecorded'):
        raise ValueError('Campaign recipient intent already has original native dispatch evidence')
    inference = context['inference']
    payload = adapter.verify_campaign_payload(inference)
    require_payload_support()
    return {'context_digest': turns[0]['context_digest'], 'role': context['role'], 'native_id': native_id,
            'source_executable': inference['executable'], **payload}


@contextmanager
def _existing_campaign_session_lock(state, session_id):
    import fcntl

    path = state.root / 'runs' / (agent_sources.session_id(session_id) + '.session.lock')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as lock:
        opened = os.fstat(lock.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError('Original Campaign native slot is unavailable')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        selected = path.stat(follow_symlinks=False)
        if (selected.st_dev, selected.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError('Original Campaign native slot changed during observation')
        yield


@contextmanager
def released_campaign_slot(state, project_id, session_id, run_id, binding, *, require_latest=True):
    """Verify an exact stopped turn while holding the available original native slot."""
    with _existing_campaign_session_lock(state, session_id):
        if require_latest:
            turn = _session_turns(state, project_id, session_id)[-1]
            if turn['id'] != run_id:
                raise RecipientBlocked('stale_parent')
        else:
            record = agent_sources.record(state, project_id, run_id)
            if record.get('kind') != 'native-agent-run' or record.get('session', {}).get('id') != session_id:
                raise ValueError('Historical Campaign turn belongs to a different native slot')
            turn, verified = _session_outcome(state, record)
            if not verified:
                raise ValueError('Historical Campaign turn lacks a durable final')
        folder = agent_sources.turn_folder(state, run_id)
        native_id = turn.get('native_session', {}).get('id')
        if native_id is None and turn['session']['parent_run'] is not None:
            # A stopped continuation can have a confirmed no-payload outcome.
            native_id = _session_request(folder, turn)['native_id']
        if (turn.get('execution_stopped') is not True or turn.get('status') == 'unknown'
                or native_id != binding['native_id'] or turn['context_digest'] != binding['context_digest']
                or turn['role'] != binding['role']):
            raise ValueError('Campaign native slot has no matching stopped turn')
        if not require_latest and 'output' in turn:
            _require_campaign_cleanup(state, folder, turn)
        yield {'session_id': session_id, 'run_id': run_id, 'request_sha256': turn['request_sha256'],
               'context_digest': turn['context_digest'], 'native_id': binding['native_id']}


def _require_campaign_cleanup(state, folder, turn):
    owner = _dispatch_packet(folder, 'owner', turn['request_sha256'])
    raw = agent_sources.artifact(state.root / 'runs' / turn['id'], 'process-cleanup.json',
                                  agent_sources.PACKET_BYTES, confirm_durable=True)
    cleanup = parse_json(raw.decode('utf-8'), 'Original Campaign turn cleanup', finite=True, bounded=True)
    payload = turn.get('payload_exec')
    if (owner is None or not isinstance(cleanup, dict) or cleanup.get('kind') != 'supervised-process-cleanup'
            or cleanup.get('owner') != owner.get('identity') or cleanup.get('remaining_children') != []
            or cleanup.get('returncode') != turn.get('returncode')
            or cleanup.get('model_waited') is not (turn.get('returncode') is not None)
            or (payload is not None and cleanup.get('model') != payload['direct_child'])):
        raise ValueError('Historical Campaign turn lacks its original process cleanup')


def _dispatch_packet(folder: Path, name: str, request_digest: str) -> dict | None:
    path = folder / name
    try:
        packet = agent_sources.packet(path, confirm_durable=name == 'native-start')
    except FileNotFoundError as error:
        if error.filename == str(path):
            return None
        raise ValueError(f'Continuation {name} receipt is incomplete') from error
    if not isinstance(packet, dict) or packet.get('request_sha256') != request_digest:
        raise ValueError(f'Continuation {name} differs from its original request')
    return packet


def _process_identity(value) -> bool:
    if (not isinstance(value, dict) or value.keys() != {'pid', 'start_ticks', 'boot_id'}
            or type(value['pid']) is not int or value['pid'] <= 0):
        return False
    ticks, boot_id = value.get('start_ticks'), value.get('boot_id')
    return (isinstance(ticks, str) and len(ticks) <= 20 and ticks.isascii() and ticks.isdecimal()
            and isinstance(boot_id, str) and len(boot_id) == 36)


def _matches_continuation(record, receipt):
    session, submitted = record.get('session'), record.get('submitted')
    return (isinstance(session, dict) and isinstance(submitted, dict)
            and session.get('id') == receipt['session_id']
            and session.get('parent_run') == submitted.get('parent_run') == receipt['parent_run_id']
            and submitted.get('intent_id') == receipt['intent_id'])


def _continuation_without_reservation(state, project_id, folder, receipt):
    session_id = receipt['session_id']
    root = agent_sources.find_run(state, project_id, session_id)
    if (root is None or root.get('kind') != 'native-agent-run'
            or root.get('session') != {'id': session_id, 'parent_run': None, 'ordinal': 0}):
        return receipt
    reason = 'Original continuation request evidence is incomplete'
    try:
        request = agent_sources.packet(folder, 'request.json')
    except FileNotFoundError as error:
        if error.filename == str(folder):
            return receipt
    except (OSError, ValueError):
        pass
    else:
        if (not isinstance(request, dict) or request.get('project') != project_id
                or request.get('run_id') != receipt['run_id'] or not _matches_continuation(request, receipt)):
            raise ValueError('Continuation request differs from the selected project, session, parent or intent')
        reason = 'Original continuation request has no verified reservation'
    return dict(receipt, dispatch='incomplete', dispatch_error=reason)


def _payload_timing(request, run, process):
    payload, clock = run.get('payload_exec'), request.get('clock')
    if (not isinstance(payload, dict) or not isinstance(clock, dict)
            or payload.get('status') != 'observed' or payload.get('direct_child') != process
            or clock.get('boot_id') != process['boot_id']):
        return None
    authorized, observed = clock.get('boottime_ns'), payload.get('observed_boottime_ns')
    if type(authorized) is not int or type(observed) is not int or not 0 <= authorized <= observed:
        return None
    return {'clock': 'linux_boottime', 'authorization_to_observed_exec_ns': observed - authorized}


def continuation_receipt(state: State, project_id: str, session_id: str, parent_run_id: str, intent_id: str) -> dict:
    """Observe one continuation and its existing dispatch evidence without sending it."""
    ident = continuation_run_id(session_id, intent_id)
    agent_sources.session_id(parent_run_id, 'Parent run')
    state.project(project_id)
    receipt = {'session_id': session_id, 'parent_run_id': parent_run_id, 'intent_id': intent_id,
               'run_id': ident, 'dispatch': 'unrecorded', 'native_start': {'status': 'unrecorded'}, 'run': None}
    folder = agent_sources.turn_folder(state, ident)
    saved = agent_sources.find_run(state, project_id, ident)
    if saved is None:
        return _continuation_without_reservation(state, project_id, folder, receipt)
    if saved.get('kind') != 'native-agent-run' or not _matches_continuation(saved, receipt):
        raise ValueError('Continuation receipt differs from the selected session, parent or intent')
    request = _session_request(folder, saved)
    try:
        run, final_verified = _session_outcome(state, saved, request=request)
    except (OSError, ValueError) as error:
        run = dict(saved, status='unknown', execution_stopped=False, error='Original outcome unavailable: ' + str(error))
        final_verified = False
    receipt['run'] = run
    # Start, owner and attempt receipts are read in reverse publication order.
    # A racing publication cannot appear to have skipped its predecessor.
    start = None
    try:
        start = _dispatch_packet(folder, 'native-start', saved['request_sha256'])
    except (OSError, ValueError) as error:
        receipt['native_start'] = {'status': 'incomplete', 'error': str(error)}
    evidence = set()
    owner = None
    try:
        for name in ('owner', 'attempt'):
            packet = _dispatch_packet(folder, name, saved['request_sha256'])
            if packet is None:
                continue
            if name == 'owner':
                owner = packet.get('identity')
                if not _process_identity(owner):
                    raise ValueError('Continuation owner receipt lacks its process identity')
            evidence.add(name)
        if 'attempt' not in evidence and ('owner' in evidence or final_verified or saved.get('finished') is not None):
            raise ValueError('Continuation has later evidence but no original attempt')
        # The caller can record a failed supervisor launch before any owner
        # starts. Other finals and a failed native invocation require an owner.
        if ('owner' not in evidence and final_verified
                and (run['status'] != 'failed' or 'output' in run or 'returncode' in run)):
            raise ValueError('Continuation outcome has no original owner receipt')
    except (OSError, ValueError) as error:
        receipt.update(dispatch='incomplete', dispatch_error=str(error))
    else:
        receipt['dispatch'] = 'accepted' if 'owner' in evidence else 'attempted' if evidence else 'reserved'
    if start is not None:
        process = start.get('process')
        binding = {key: start.get(key) for key in ('request_sha256', 'owner', 'process')}
        if (evidence != {'attempt', 'owner'} or start.get('owner') != owner
                or not isinstance(owner, dict) or not isinstance(process, dict) or not _process_identity(process)
                or process['pid'] == owner['pid'] or process['boot_id'] != owner['boot_id']
                or int(process['start_ticks']) < int(owner['start_ticks'])
                or start.get('receipt_sha256') != agent_sources.sha(binding)):
            receipt['native_start'] = {'status': 'incomplete', 'error': 'Native start differs from its original attempt or owner'}
        else:
            try:
                active = processes.identity(process['pid']) == process
            except (OSError, ValueError):
                active = False
            if active and final_verified and run['execution_stopped']:
                receipt['native_start'] = {'status': 'incomplete', 'error': 'Live child differs from the original stopped outcome'}
            else:
                receipt['native_start'] = {'status': 'running' if active else 'started', 'process': process}
                if final_verified and run['execution_stopped']:
                    timing = _payload_timing(request, run, process)
                    if timing is not None:
                        receipt['native_start']['payload_timing'] = timing
    elif receipt['native_start']['status'] == 'unrecorded' and run.get('native_start_error'):
        receipt['native_start'] = {'status': 'incomplete', 'error': run['native_start_error']}
    return receipt


def campaign_recipient_receipt(state, gate):
    selected = gate.declaration
    receipt = continuation_receipt(state, gate.files.project, selected['session_id'], selected['parent_run_id'],
                                   selected['intent_id'])
    run = receipt['run']
    if (receipt['run_id'] != gate.attempt['native_run_id']
            or (run is not None
                and (run['submitted'] != gate.submission() or run['context_digest'] != gate.binding['context_digest']))):
        raise ValueError('Campaign native receipt does not bind the original selected recipient')
    return receipt


class _SessionSlotTimeout(TimeoutError):
    """The selected continuation expired before admission."""


def _continuation_parent(state, project_id, session_id, parent_run_id, ident, submitted, gate, *,
                         revocation_project=None):
    turns = _session_turns(state, project_id, session_id)
    if len(turns) >= _MAX_SESSION_TURNS:
        raise ValueError(f'This session reached its {_MAX_SESSION_TURNS}-turn limit; no new turn was reserved')
    latest = turns[-1]
    root = turns[0]
    context = _read_session_context(state, root)
    context_digest = root['context_digest']
    if gate is not None:
        gate.require_turn_context(context_digest, context['role'])
    revocation = None
    try:
        if revocation_project is None:
            _validate_session_authority(state, context)
        else:
            if gate is None:
                raise RuntimeError("Campaign authority check requires a recipient gate")
            generation = context.get('authority_revision', context['project_revision'])
            if generation != gate.opening['plan']['assignment']['assignee']['generation']:
                raise ValueError('Frozen Campaign expert generation differs from its native context')
            _validate_session_authority(state, context, project=revocation_project)
    except _SessionAuthorityRevoked as error:
        if gate is None:
            raise
        revocation = error
    try:
        agent_sources.turn_folder(state, ident).lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError('Original continuation evidence has no verified reservation; read its continuation receipt')
    if gate is not None and latest['id'] != parent_run_id and revocation is None:
        raise RecipientBlocked('stale_parent')
    if (latest['id'] != parent_run_id or latest.get('status') in ('unknown', 'reserved', 'running')
            or latest.get('execution_stopped') is not True
            or not latest.get('native_session', {}).get('id')):
        raise ValueError('Select the latest stopped turn with its saved native UUID; consumed or unknown parents cannot be dispatched')
    if gate is not None:
        selected = (ident, session_id, context_digest, context['role'], latest['native_session']['id'], submitted)
        if revocation is not None:
            gate.require_turn_identity(*selected)
            raise revocation
        gate.require_turn(state, *selected)
    return latest, len(turns), context, context_digest


def _continuation_submission(parent_run_id, prompt, revision, intent_id, timeout, campaign_recipient):
    submitted = {'parent_run': parent_run_id, 'prompt': prompt, 'expected_revision': revision,
                 'timeout': timeout, 'intent_id': intent_id}
    if campaign_recipient is not None:
        submitted['campaign_recipient'] = campaign_recipient
    return submitted


def campaign_preclaim_revoked(state, gate, selected):
    """Establish a no-effect refusal from the original native slot and frozen submission."""
    from ergora.configuration import registrations

    project_id, session_id = gate.files.project, selected['session_id']
    parent_run_id, intent_id = selected['parent_run_id'], selected['intent_id']
    try:
        with _existing_campaign_session_lock(state, session_id):
            project = state.project(project_id)
            assignee = gate.opening['plan']['assignment']['assignee']
            if (registrations.publication_identity(state.root, project) != gate.opening['registration']
                    or projects.native_authority_revision(project, assignee['role']) <= assignee['generation']):
                return False
            original = continuation_receipt(state, project_id, session_id, parent_run_id, intent_id)
            if original['dispatch'] != 'unrecorded' or original['run_id'] != gate.attempt['native_run_id']:
                return False
            submitted = _continuation_submission(parent_run_id, selected['prompt'], gate.opening['project_revision'],
                                                intent_id, selected['timeout_seconds'], gate.reference)
            _continuation_parent(state, project_id, session_id, parent_run_id, original['run_id'],
                                 submitted, gate, revocation_project=project)
    except _SessionAuthorityRevoked:
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return False


def continue_session(state: State, project_id: str, session_id: str, parent_run_id: str, prompt: str, *,
                     expected_revision: int, intent_id: str, timeout: int = 300, wait_for_slot: bool = False,
                     campaign_recipient: dict | None = None) -> dict:
    ident = continuation_run_id(session_id, intent_id)
    agent_sources.session_id(parent_run_id, 'Parent run')
    _session_prompt(prompt, timeout)
    submitted = _continuation_submission(parent_run_id, prompt, expected_revision, intent_id, timeout,
                                        campaign_recipient)

    def observe_existing():
        existing = agent_sources.find_run(state, project_id, ident)
        if existing is not None:
            if existing['submitted'] != submitted or existing['session']['id'] != session_id:
                raise ValueError('Turn intent was already consumed by a different request')
            return _observe_session_run(state, existing)

    observed = observe_existing()
    if observed is not None:
        return observed
    gate = RecipientGate.load(state.root, project_id, campaign_recipient) if campaign_recipient is not None else None
    clock = None
    if wait_for_slot:
        clock = gate.native_clock if gate is not None and gate.native_clock is not None else budget_clock.authorize(timeout)
        parent = agent_sources.find_run(state, project_id, parent_run_id)
        if parent is None or parent.get('session', {}).get('id') != session_id:
            raise ValueError('Wait requires a recorded parent from the selected session')

    lock_path = state.root / 'runs' / (session_id + '.session.lock')
    with ExitStack() as resources:
        while True:
            if gate is not None:
                gate.require_open()
            try:
                lock = resources.enter_context(file_lock(lock_path, blocking=False))
            except BlockingIOError:
                if clock is None:
                    raise
                remaining = budget_clock.remaining(clock, timeout)
                if gate is not None:
                    remaining = min(remaining, gate.remaining())
                if remaining <= 0:
                    raise _SessionSlotTimeout('Timed out waiting for the original session slot') from None
                time.sleep(min(.1, remaining))
            else:
                break

        observed = observe_existing()
        if observed is not None:
            return observed
        latest, ordinal, context, context_digest = _continuation_parent(
            state, project_id, session_id, parent_run_id, ident, submitted, gate)
        return _reserve_session_turn(state, project_id, session_id, latest, ident, ordinal, prompt, timeout,
                                     clock or budget_clock.authorize(timeout), context, context_digest,
                                     submitted, lock, check_admission_deadline=wait_for_slot, gate=gate)


def _current_original_memories(state: State, project: str, recalled: list[dict]) -> tuple[list[dict], str]:
    import ergora.improvement.memory as memory

    try:
        catalog = memory.catalog(state, project)
        if catalog['project'] != project or not isinstance(catalog['observed_at'], str):
            raise ValueError('Memory catalog differs from the selected project or lacks an observation time')
        valid = {item['record']['id']: item['record'] for item in catalog['records'] if item['validity'] == 'valid'}
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as error:
        raise ValueError('Cannot validate the original memory selection before continuation: ' + str(error)) from error
    return [record for record in recalled if valid.get(record['id']) == record], catalog['observed_at']


def _continuation_suffix(state: State, project: str, context: dict, recalled: list[dict]) -> tuple[str, list[dict]]:
    suffix = context['suffix']
    # The writer adds recall after all Skill bodies and before the optional
    # JSON template block. JSON escapes newlines within both generated blocks.
    skills, heading, material = suffix.rpartition(_RECALL_HEADING)
    recall, template_heading, template = material.partition(_TEMPLATE_ROLE_HEADING)
    if not heading or bool(template_heading) != bool(context['template']):
        raise ValueError('Frozen session recall has no complete original material block')
    original = parse_json(recall, 'Frozen session recall', finite=True, bounded=True)
    if (not isinstance(original, dict) or original.keys() != {'project', 'backend', 'observed_at', 'results'}
            or original['project'] != project or original['results'] != recalled):
        raise ValueError('Frozen session recall differs from its original project or selected memory records')

    retained, observed_at = _current_original_memories(state, project, original['results'])
    if retained == recalled:
        return suffix, retained
    current = '\n\nEarlier native turns may contain historical project memories. Use this turn’s recall as current.'
    if retained:
        projected = {**original, 'results': retained, 'validity_observed_at': observed_at}
        current += heading + json.dumps(projected, ensure_ascii=False)
    return skills + current + template_heading + template, retained


def _reserve_session_turn(state, project, root, parent, ident, ordinal, prompt, timeout, clock, context, digest,
                          submitted, lock, *, check_admission_deadline=False, gate=None):
    selected = _validate_session_authority(state, context)
    if type(submitted['expected_revision']) is not int or submitted['expected_revision'] != selected['revision']:
        raise ValueError('Turn requires the current project revision; reload the project and session')
    recalled = context['context']['memories'] if parent is not None else []
    suffix, retained = (_continuation_suffix(state, project, context, recalled) if recalled
                        else (context['suffix'], []))
    full_prompt = prompt + suffix
    if len(full_prompt.encode('utf-8')) > 10_000_000:
        raise ValueError('Complete session prompt exceeds 10 MB; it was not truncated')
    session = {'id': root, 'parent_run': parent['id'] if parent else None, 'ordinal': ordinal}
    original_prompt = full_prompt
    policy = context.get('correction_suggestions')
    if gate is not None and policy is not None:
        policy = {**policy, 'available': False, 'reason': 'Campaign authorizes only the frozen native continuation'}
    correction = None
    task = None
    admitted = False

    def require_time():
        if (check_admission_deadline or recalled) and budget_clock.remaining(clock, timeout) <= 0:
            if check_admission_deadline:
                raise _SessionSlotTimeout('Timed out waiting for the original session slot')
            raise SessionRejected('Original turn expired before memory admission', submitted['intent_id'])

    def admit():
        nonlocal admitted
        # A correction's frozen source can be the first durable write for this intent.
        if admitted:
            return
        require_time()
        if recalled:
            try:
                current, _ = _current_original_memories(state, project, recalled)
            except ValueError as error:
                raise SessionRejected(str(error), submitted['intent_id']) from error
            if current != retained:
                raise SessionRejected('Originally selected memory changed before continuation admission',
                                      submitted['intent_id'])
            require_time()
            if gate is not None:
                gate.require_open(native_clock=clock, native_timeout=timeout)
        admitted = True

    if policy is not None:
        correction = {**policy, 'proposal_id': None}
        if policy['available']:
            try:
                task = document_corrections.prepare_native(state, project, ident, session, submitted,
                    selected['revision'], clock, path=policy['target'],
                    before_publish=admit if check_admission_deadline or recalled else None)
                proposed_prompt = full_prompt + '\n\n' + document_corrections.native_prompt(task)
                if len(proposed_prompt.encode('utf-8')) > 10_000_000:
                    raise ValueError('Complete suggestion material cannot fit the original native prompt allowance')
                full_prompt = proposed_prompt
                correction.update(proposal_id=task['proposal_id'], request_sha256=task['request_sha256'])
            except (_SessionSlotTimeout, SessionRejected, document_corrections.NativePreparationConflict):
                raise
            except (OSError, ValueError, KeyError, TypeError) as error:
                correction.update(available=False, reason=str(error))
                task = None
    request = {'run_id': ident, 'project': project, 'session': session, 'submitted': submitted,
               'context_digest': digest, 'prompt': full_prompt, 'schema': context['schema'],
               'clock': clock, 'timeout': timeout, 'native_id': parent['native_session']['id'] if parent else None}
    if correction is not None:
        request['correction_suggestion'] = correction
    try:
        try:
            encoded_request = agent_sources.encode(request)
        except ValueError:
            if correction is None:
                raise
            request.pop('correction_suggestion')
            request['prompt'] = full_prompt = original_prompt
            task = None
            encoded_request = agent_sources.encode(request)
    except ValueError as error:
        raise SessionRejected(str(error), submitted['intent_id']) from error
    folder = agent_sources.turn_folder(state, ident)
    with gate.admission(native_clock=clock, native_timeout=timeout) if gate is not None else nullcontext():
        admit()
        _publish_session_packet(folder, {'request.json': encoded_request})
        document = {'id': ident, 'project': project, 'kind': 'native-agent-run', 'role': context['role'],
                    'binding': context['binding'], 'project_revision': selected['revision'],
                    'template': context['template'], 'session': session, 'submitted': submitted,
                    'context_digest': digest, 'request_sha256': hashlib.sha256(encoded_request).hexdigest(),
                    'prompt_sha256': hashlib.sha256(full_prompt.encode()).hexdigest(),
                    'started': now(), 'status': 'reserved', 'formal_execution_authorized': False}
        _store(state, document)
    try:
        if task is not None:
            document_corrections.bind_native(state, project, task['proposal_id'], ident)
        if budget_clock.remaining(clock, timeout) <= 0:
            return _observe_session_run(state, document)
        _publish_session_packet(folder / 'attempt', {'record.json': agent_sources.encode({'request_sha256': document['request_sha256']})})
    except BaseException as error:
        # The attempt packet may be absent or unconfirmed. A final requires its original attempt.
        document.update(status='unknown', error=f'{type(error).__name__}: {error}')
        with _preserve_escaping_error(error, 'Could not store original session reservation fault'):
            _store(state, document)
        raise
    environment = dict(os.environ)
    source = str(IMPORT_ROOT)
    environment['PYTHONPATH'] = source + (os.pathsep + environment['PYTHONPATH'] if environment.get('PYTHONPATH') else '')
    argv = [sys.executable, '-c', 'from ergora.agents.runs import session_main; session_main()',
            str(state.root), ident, str(lock.fileno())]
    try:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env=environment, pass_fds=(lock.fileno(),), start_new_session=True)
    except OSError as error:
        failed = dict(document, status='failed', error=str(error), execution_stopped=True)
        _store_session_final(state, folder, failed)
        return failed
    notified = False
    while True:
        try:
            child.wait(timeout=.2)
            break
        except subprocess.TimeoutExpired:
            if not notified and budget_clock.remaining(clock, timeout) <= 0:
                try:
                    processes.notify_identity(processes.identity(child.pid), signal.SIGTERM)
                    notified = True
                except (OSError, ValueError):
                    pass
        except KeyboardInterrupt:
            stop_session(state, project, root, ident, intent_id='caller-interrupted')
    return _observe_session_run(state, document, full_preview=True)


def stop_session(state: State, project_id: str, session_id: str, run_id: str, *, intent_id: str) -> dict:
    agent_sources.session_id(intent_id, 'Stop intent')
    document = agent_sources.record(state, project_id, agent_sources.session_id(run_id))
    if document.get('session', {}).get('id') != agent_sources.session_id(session_id):
        raise ValueError('Stop must select this project and session turn')
    folder = agent_sources.turn_folder(state, run_id)
    stop = {'project': project_id, 'session': session_id, 'run_id': run_id,
            'request_sha256': document['request_sha256'], 'intent_id': intent_id}
    recipient = document['submitted'].get('campaign_recipient')
    if recipient is not None:
        admission = file_lock(CampaignFiles(state.root, project_id, recipient['campaign']).lock, blocking=False)
    elif 'active_fixed_check' in document['submitted']:
        admission = file_lock(folder / 'active-send.lock', blocking=False)
    else:
        admission = nullcontext()
    with admission:
        if (folder / 'stop').exists():
            if agent_sources.packet(folder / 'stop') != stop:
                raise ValueError('The original stop request is already recorded')
            agent_sources.sync_directory_chain(folder / 'stop')
        else:
            _publish_session_packet(folder / 'stop', {'record.json': agent_sources.encode(stop)})
    notification = 'unconfirmed'
    try:
        owner = agent_sources.packet(folder / 'owner')
        if owner['request_sha256'] != document['request_sha256']:
            raise ValueError('Turn owner differs from the stopped request')
        processes.notify_identity(owner['identity'], signal.SIGTERM)
        notification = 'sent'
    except (OSError, ValueError) as error:
        notification = str(error)
    return {'run_id': run_id, 'stop_requested': True, 'notification': notification,
            'run': _observe_session_run(state, document)}


def session_main():
    """One explicit ordinary turn. Only this process owns native descendants."""
    home, ident, inherited = sys.argv[1:]
    state = State(Path(home))
    fd = int(inherited)
    document = agent_sources.find_run(state, agent_sources.packet(agent_sources.turn_folder(state, ident), 'request.json')['project'], ident)
    if document is None:
        raise ValueError('Session turn has no original reservation')
    root = document['session']['id']
    lock_path = state.root / 'runs' / (root + '.session.lock')
    if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != (lock_path.stat().st_dev, lock_path.stat().st_ino):
        raise ValueError('Session turn lacks its original inherited lifecycle lock')
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    folder = agent_sources.turn_folder(state, ident)
    request = agent_sources.packet(folder, 'request.json')
    if (agent_sources.sha(request) != document['request_sha256']
            or agent_sources.packet(folder / 'attempt')['request_sha256'] != document['request_sha256']):
        raise ValueError('Session effect differs from its consumed attempt')
    owner = processes.identity(os.getpid())
    stopping = False
    expired = False
    gate = None
    campaign_blocker = None
    observed_stop = False
    start_writer = None
    start_error = None

    def cancel(_signum, _frame):
        nonlocal stopping
        stopping = True
        processes.cancel_supervised()

    def should_stop():
        nonlocal expired
        nonlocal campaign_blocker
        nonlocal observed_stop
        if gate is not None:
            if observed_stop:
                return True
            if (folder / 'stop').exists():
                observed_stop = True
                return True
            try:
                campaign_blocker = gate.blocker()
            except (OSError, ValueError):
                campaign_blocker = 'authority_unavailable'
            if campaign_blocker is not None:
                observed_stop = True
                return True
        try:
            expired = budget_clock.remaining(request['clock'], request['timeout']) <= 0
        except ValueError:
            expired = True
        requested = stopping or expired or (folder / 'stop').exists()
        if gate is not None:
            observed_stop = requested
        return requested

    def publish_native_start(process):
        nonlocal start_writer, start_error
        binding = {'request_sha256': document['request_sha256'], 'owner': owner, 'process': process}

        def persist():
            nonlocal start_error
            try:
                _publish_session_packet(folder / 'native-start', {'record.json': agent_sources.encode({
                    **binding, 'receipt_sha256': agent_sources.sha(binding)})})
            except (OSError, ValueError) as error:
                start_error = str(error)

        # The sole native reaper must keep polling even while storage stalls.
        try:
            start_writer = Thread(target=persist, daemon=True)
            start_writer.start()
        except RuntimeError as error:
            start_writer = None
            start_error = str(error)

    invocation_entered = False
    escaping = None
    document['execution_stopped'] = False
    try:
        _publish_session_packet(folder / 'owner', {'record.json': agent_sources.encode({
            'identity': owner, 'request_sha256': document['request_sha256']})})
        signal.signal(signal.SIGTERM, cancel)
        signal.signal(signal.SIGINT, cancel)
        context = _read_session_context(state, document)
        _validate_session_authority(state, context)
        recipient = request['submitted'].get('campaign_recipient')
        if recipient is not None:
            gate = RecipientGate.load(state.root, document['project'], recipient)
            gate.require_turn(state, ident, root, request['context_digest'], document['role'],
                              request['native_id'], request['submitted'])
        if should_stop():
            document.update(status='cancelled', error='Turn stopped or expired before native effect')
        else:
            environment = dict(os.environ, CODEX_HOME=context['native_home'])
            native = {'configuration': context['inference'], 'native_id': request['native_id']}
            remaining = budget_clock.remaining(request['clock'], request['timeout'])
            if gate is not None:
                remaining = min(remaining, gate.remaining())
            invocation_entered = True
            if 'active_fixed_check' in request['submitted']:
                from ergora.agents import active_fixed_check as active
                document.update(active.run(state, document, request, context, environment, fd, max(.01, remaining),
                    should_stop=should_stop, check_authority=lambda: _validate_session_authority(state, context, verify_executable=False),
                    publish=_publish_session_packet))
            else:
                document.update(agents.invoke(context['binding'], context['role'], request['prompt'], Path(context['repo']),
                    state.root / 'runs' / ident, cast(int, max(.01, remaining)),
                    request['schema'], env=environment, supervised=True, lock_fd=fd, session=native, stop_requested=should_stop,
                    **({'launch_prefix': gate.command_prefix(ident, fd), 'payload_executable': gate.payload_identity(),
                        'record_lifecycle': True} if gate is not None else {}),
                    on_start=publish_native_start if request['session']['parent_run'] is not None else None))
        if expired or campaign_blocker == 'expired':
            document['status'] = 'timed_out'
        document['execution_stopped'] = True
    except RecipientBlocked as error:
        outcome = 'timed_out' if str(error) in ('expired', 'native_turn_expired') else 'cancelled'
        document.update(status=outcome, error=str(error), execution_stopped=True)
    except (OSError, ValueError, TypeError, KeyError) as error:
        document.update(status='unknown' if invocation_entered else 'failed', error=str(error),
                        execution_stopped=not invocation_entered)
    except BaseException as error:
        escaping = error
        document.update(status='unknown' if invocation_entered else 'failed', error=f'{type(error).__name__}: {error}',
                        execution_stopped=not invocation_entered)
    try:
        if start_writer is not None:
            while start_writer.is_alive() and not should_stop():
                start_writer.join(timeout=.2)
            if start_writer.is_alive():
                start_error = 'Original native start receipt publication remained pending at stop or deadline'
        if start_error is None and document.get('payload_exec', {}).get('status') == 'unverified':
            start_error = 'Selected native payload exec was not verified'
        if campaign_blocker is not None:
            document['campaign_recipient_blocker'] = campaign_blocker
        if start_error is not None:
            document['native_start_error'] = start_error
        if document['execution_stopped']:
            try:
                # The native owner has returned from its only reaper. Persist only our
                # own closed artifacts; this is not a claim about provider-internal DBs.
                for output in (state.root / 'runs' / ident, state.root / 'runs' / (ident + '.protocol')):
                    if not output.exists():
                        continue
                    for path in output.iterdir():
                        if is_link(path) or not path.is_file():
                            raise ValueError('Native output archive contains a non-ordinary file')
                        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                        try:
                            agent_sources.sync_descriptor(descriptor)
                        finally:
                            os.close(descriptor)
                    agent_sources.sync_directory_chain(output)
                if document.get('result_sha256') is not None:
                    name = 'result.json' if request['schema'] is not None else 'result.txt'
                    if hashlib.sha256(agent_sources.artifact(state.root / 'runs' / ident, name, 8_388_608)).hexdigest() != document['result_sha256']:
                        raise ValueError('Durable result readback differs from the original result')
            except (OSError, ValueError) as error:
                document.update(status='unknown', error='Native artifacts lack durable confirmation: ' + str(error))
    except BaseException as error:
        if escaping is None:
            escaping = error
            document.update(status='unknown', error=f'{type(error).__name__}: {error}')
        else:
            escaping.add_note(f'Could not confirm original session evidence: {type(error).__name__}: {error}')
    _store_session_final(state, folder, document, escaping)
    if escaping is not None:
        raise escaping
    correction = request.get('correction_suggestion', {})
    if (correction.get('available') and correction.get('proposal_id')
            and document['status'] == 'succeeded' and document['execution_stopped'] is True):
        # Original native final/result remain authoritative. A missing
        # learning completion is only observed as unavailable/unknown.
        with suppress(OSError, ValueError, KeyError, TypeError):
            document_corrections.complete_native(state, document['project'], correction['proposal_id'], ident,
                remaining=lambda: -1 if should_stop() else budget_clock.remaining(request['clock'], request['timeout']))
