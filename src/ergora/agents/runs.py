"""Invoke an admitted Agent, account for time and settle its original result."""

import copy
import hashlib
import importlib.util
import math
import os
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.agents.mcp.audit as mcp_audit
import ergora.agents.mcp.scope as mcp_scope
import ergora.agents.mcp.server as task_mcp
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.agent_sources as agent_sources
from ergora.agents import run_inspection
from ergora.agents.attempts import report_sources, run_admission, run_delivery, run_records
from ergora.agents.backend_adapters.base import ProgressEvent
from ergora.agents.mcp import search_host
from ergora.agents.sessions import session_dispatch
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.definitions import evidence_report
from ergora.definitions.bundles import parse_json
from ergora.evidence import mcp_cleanup, surface_facts
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS, LeafClock
from ergora.runtime.process import process_identity, process_tree
from ergora.storage.state import State, now


def run_agent(state: State, project_id: str, role: str, prompt: str, timeout: int = 300,
              skill_names: list[str] | None = None, recall: str | None = None,
              template: str | None = None, *, session_intent: str | None = None,
              expected_revision: int | None = None, codex_config: Path | None = None,
              active_fixed_check: Path | None = None, effort: str | None = None) -> dict:
    active_locator = None
    if active_fixed_check is not None:
        from ergora.agents.checks import active_fixed_check as active
        if session_intent is None or codex_config is None or role != 'reviewer' or template is not None:
            raise ValueError('Active fixed-check delivery requires a saved plain reviewer session and explicit Codex configuration')
        active_locator = active.read_locator(active_fixed_check)
    if session_intent is not None:
        return session_dispatch._start_session(state, project_id, role, prompt, timeout, skill_names, recall, template,
                              session_intent, expected_revision, codex_config, active_locator, effort=effort)
    prepared, schema, document, configuration = run_admission._prepare_role(
        state, project_id, role, prompt, timeout, skill_names, recall, template, effort=effort)
    document.pop('suffix')
    document.pop('schema')
    run_id = uuid.uuid4().hex
    output = state.root / 'runs' / run_id
    invocation_entered = False
    escaping = None
    document.update(id=run_id, started=now(), status='running',
                    configuration=configuration,
                    prompt_sha256=hashlib.sha256(prepared.encode()).hexdigest())
    try:
        cwd = Path(state.project(project_id)['repo'])
        document["binding"] = agent_backends.effective_leaf_binding(document["binding"], codex_config, "native")
        document["effective_effort"] = components.binding_effort(document["binding"])
        run_records._store(state, document)
        invocation_entered = True
        document.update(agents.invoke(document['binding'], role, prepared, cwd, output, timeout, schema,
                                      codex_config=codex_config))
    except (OSError, ValueError) as error:
        document.update(status='failed', error=agents.invocation_error(error))
        run_records._record_pre_launch_stage_timing(document, output, 'native', error_kind=type(error).__name__)
    except BaseException as error:
        escaping = error
        document.update(status='unknown' if invocation_entered else 'failed', error=f'{type(error).__name__}: {agents.invocation_error(error)}')
        raise
    finally:
        with run_records._preserve_escaping_error(escaping, 'Could not store original Agent outcome'):
            document['finished'] = now()
            run_records._store(state, document)
    return document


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
        scope_doc = mcp_cleanup.read_scope(Path(scope["path"]), scope["sha256"])
        audit_raw = mcp_audit.read_audit(native_audit)
        mcp_cleanup.verify_cleanup(audit_raw, scope["sha256"])
        adapter = agent_backends.for_binding(document["binding"])
        delivered = adapter.delivered_task_mcp_read_digests(output, scope_doc)
        mcp_audit.verify_reads(scope_doc, audit_raw, delivered_output_digests=delivered)
        return run_delivery.external_delivery(scope_doc, audit_raw, delivered)
    except mcp_audit.IncompleteResourceCoverageError as error:
        _record_host_validation_failure(document, failure_kind=mcp_audit.INCOMPLETE_EVIDENCE_DELIVERY,
                                        error_message=str(error), diagnostic=error.diagnostic())
        return {}


def _report_audience(prepared: dict, *, trusted_envelope: bool) -> bool | None:
    leaf = next(item for item in prepared["composition"]["instances"] if item["path"] == prepared["request"]["instance"])
    if not evidence_report.is_evidence_report_leaf(leaf):
        return None
    return evidence_report.public_audience_from_input(
        prepared["task"], prepared.get("leaf_envelope"), trusted_envelope=trusted_envelope,
    )


def _apply_post_validation(
    state: State, document: dict[str, Any], output: Path, delivery: dict,
    post_validate: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None] | None, saved: dict,
    *, _trusted_report_envelope: bool,
) -> None:
    """Validate the original result once before persisting success or invoking caller checks."""
    public = _report_audience(saved, trusted_envelope=_trusted_report_envelope)
    if public is None and post_validate is None:
        return
    expected_sha = document.get("result_sha256")
    raw = agent_sources.artifact(output, "result.json", agent_definitions.MAX_RESULT_BYTES)
    if not isinstance(expected_sha, str) or hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("Completed native result.json digest differs from recorded result_sha256")
    parsed = parse_json(raw.decode("utf-8"), "Agent result", finite=True, bounded=True)
    if not isinstance(parsed, dict):
        raise ValueError("Completed native result.json must decode to a JSON object")
    if public is not None:
        try:
            payload = evidence_report.validate_evidence_report_document(parsed, public_audience=public)
            document.update(report_sources.assess(state, document, saved, payload,
                                                  trusted_envelope=_trusted_report_envelope))
            document["trusted_report_envelope"] = _trusted_report_envelope
        except evidence_report.InvalidEvidenceReportError as error:
            _record_host_validation_failure(document, failure_kind=evidence_report.INVALID_EVIDENCE_REPORT,
                                            error_message=str(error), diagnostic=error.diagnostic())
            return
    if post_validate is None:
        return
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
              _fixed_check_proof: dict | None = None, _allow_omitted_response: bool = False,
              _trusted_report_envelope: bool = False,
              _parent_effort: tuple[str | None, str | None] | None = None,
              _execution_origin: str | None = None) -> dict:
    """Run a restricted leaf through explicit admission and retain its original authority."""
    started = time.monotonic()
    external_artifacts, repo_view = copy.deepcopy((external_artifacts, repo_view))
    resolved_workspace: Path | None = None
    verified_ws_identity: dict[str, Any] | None = None
    if mode == "workspace-task-mcp":
        if workspace is None:
            raise ValueError("Workspace Task MCP requires an explicit workspace directory")
        resolved_workspace, verified_ws_identity = run_admission._validate_run_workspace(workspace, workspace_identity)
    elif workspace is not None or workspace_identity is not None:
        raise ValueError(f"Explicit workspace directory is not allowed in {mode} mode")
    prepared, document = run_admission._admit_input(state, project_id, source, backend=backend, model=model, effort=effort,
                                      requires_mcp=bool(external_artifacts) or repo_view is not None,
                                      reason=reason, mode=mode, codex_config=codex_config,
                                      use_project_bindings=use_project_bindings,
                                      allow_provider_switch=allow_provider_switch,
                                      binding_override=binding_override, input_digest=input_digest,
                                      _fixed_check_proof=_fixed_check_proof)
    _report_audience(prepared, trusted_envelope=_trusted_report_envelope)
    if resolved_workspace is not None:
        document["workspace_dir"] = str(resolved_workspace)
        document["workspace_identity"] = verified_ws_identity
    run_delivery._bind_scope_grant(state, document, mode, external_artifacts, repo_view, prepared=prepared)
    mode = str(document["policy"]["mode"])
    document["id"] = agent_sources.session_id(run_id, "Agent run ID") if run_id is not None else uuid.uuid4().hex
    cancel_before_launch = deadline is not None
    standalone = not supervised and deadline is None and remaining is None
    deadline = run_delivery._input_wall(state, document, prepared, max_timeout_seconds, timeout, deadline, started)
    document["native_input_sha256"] = run_delivery._native_input_digest(document["input_digest"],
        document.get("scope_grant_sha256", run_delivery.task_mcp_grant_digest()), document["wall_grant_sha256"])
    ceiling = document["max_timeout_seconds"]
    persistent = document["binding"].get("reasoning_effort") == "persistent"
    default_wall = standalone and timeout is None and "wall_reservation" not in document
    if inactivity_timeout is None:
        if persistent:
            # Monotonic addition can round the difference just above an integer grant.
            inactivity_timeout = min(ceiling, max(1, math.ceil(deadline - started)))
        elif default_wall:
            inactivity_timeout = min(ceiling, run_admission.DEFAULT_LEAF_INACTIVITY_TIMEOUT)
    if inactivity_timeout is not None:
        contracts.validate(inactivity_timeout, {"type": "integer", "minimum": 1, "maximum": ceiling}, "Agent inactivity timeout")
    if timeout_sources is not None:
        document["timeout_sources"] = dict(timeout_sources)
    if expected_revision is not None and document['project_revision'] != expected_revision:
        raise ValueError('Project revision changed before the workflow leaf was admitted')
    agent_backends.attach_inference_routing(document, mode=mode, codex_config=codex_config, for_receipt=True)
    if _parent_effort is not None:
        # A resolved binding includes defaults that the operator never explicitly requested.
        requested, effective = _parent_effort
        if effective != document["effective_effort"]:
            raise ValueError("Native effort differs from the admitted leaf binding")
        document["requested_effort"] = requested
    observe_direct_child_start = (run_id is not None and not supervised and mode == 'text-only'
                                  and prepared['request']['input_origin'] == 'workflow-port')
    return _run_prepared(state, prepared, document, timeout, mode=mode, codex_config=codex_config,
        result_schema=result_schema, env=env, codex_bin=codex_bin, supervised=supervised,
        workspace=resolved_workspace, workspace_lock_fd=workspace_lock_fd,
        stop_requested=stop_requested, remaining=remaining, record_lifecycle=record_lifecycle, deadline=deadline,
        cancel_before_launch=cancel_before_launch,
        check_unstarted_stop=default_wall and max_timeout_seconds is None and not persistent,
        observe_direct_child_start=observe_direct_child_start, inactivity_timeout=inactivity_timeout,
        on_progress=on_progress,
        external_artifacts=external_artifacts, repo_view=repo_view,
        post_validate=post_validate, _trusted_report_envelope=_trusted_report_envelope,
        _execution_origin=_execution_origin,
        **({'allow_omitted_response': True} if _allow_omitted_response else {}))


def run_workspace(state: State, project_id: str, source: Path, cwd: Path, authority: dict, timeout: int, *,
                  binding: dict, codex_config: Path, result_schema: dict, env: dict,
                  codex_bin: str = 'codex', supervised: bool = False) -> dict:
    """Internal stage-driver call; only the original Executor establishes authority.

    A material snapshot remains non-authorizing. There is no CLI run-input mode
    for this operation. The original monitor owns attempts, cancellation and cwd.
    """
    contracts.validate(timeout, {"type": "integer", "minimum": 1, "maximum": MAX_AGENT_WALL_SECONDS}, "Agent timeout")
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
    document = run_admission._admission(state, project_id, prepared, backend=None, model=None,
        reason=authority['selection']['backend_reason'], mode=mode, codex_config=codex_config, binding_override=binding)
    if {key: document['policy'][key] for key in authority['selection']['policy']} != authority['selection']['policy']:
        raise ValueError('Workspace policy changed from the frozen formal work call')
    document.update(formal_call=authority, formal_execution_authorized=True)
    return _run_prepared(state, prepared, document, timeout, mode=mode, codex_config=codex_config,
        result_schema=result_schema, env=env, codex_bin=codex_bin, supervised=supervised, workspace=cwd)


def _ensure_readonly_cwd(state_root: Path) -> Path:
    ro_cwd = state_root / "ro-cwd"
    ro_cwd.mkdir(mode=0o500, exist_ok=True)
    st = ro_cwd.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError("Read-only CWD anchor must be a real directory")
    if os.name == "posix" and stat.S_IMODE(st.st_mode) != 0o500:
        os.chmod(ro_cwd, 0o500)
    if any(ro_cwd.iterdir()):
        raise ValueError("Read-only CWD anchor must be empty")
    return ro_cwd


def _run_prepared(state, prepared, document, timeout, *, mode, codex_config, result_schema, env,
                  codex_bin, supervised, workspace=None, workspace_lock_fd=None, stop_requested=None, remaining=None,
                  record_lifecycle=False, deadline=None, cancel_before_launch=False, check_unstarted_stop=False,
                  observe_direct_child_start=False,
                  allow_omitted_response=False, inactivity_timeout=None, on_progress=None,
                  external_artifacts=None, repo_view=None, post_validate=None, _trusted_report_envelope=False,
                  _execution_origin=None):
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

    run_records._store(state, document)
    try:
        if record_lifecycle:
            process_tree.prepare_supervised()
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
            run_inspection.confirm_original_input(saved, active=active)
        document.update(input_path=str(snapshot))
        if _execution_origin != "autopilot" and not (saved.get("leaf_envelope") or {}).get("parent_run_id"):
            def _publish_standalone() -> None:
                with suppress(Exception):
                    req = saved["request"]
                    task_raw = (snapshot / "task.txt").read_bytes()
                    sections, skills = workflow_definitions.measure_prompt_sections(
                        saved["composition"],
                        req["instance"],
                        task_raw,
                        shared_task_bytes=req.get("shared_task_bytes"),
                        compact_sources=bool(req.get("compact_sources")),
                        input_origin=req.get("input_origin", "operator-supplied"),
                    )
                    root_ref = saved["composition"].get("root") or {}
                    origin = (
                        _execution_origin
                        if _execution_origin in ("standalone_graph", "standalone_agent")
                        else ("standalone_graph" if req.get("input_origin") == "workflow-port" else "standalone_agent")
                    )
                    surface_facts.write_attempt_fact(
                        state.root,
                        project=document["project"],
                        run_id=run_id,
                        attempt_id=run_id,
                        payload={
                            "origin": origin,
                            "node": req["instance"],
                            "round": 1,
                            "workflow_id": root_ref.get("id"),
                            "workflow_version": root_ref.get("version"),
                            "input_digest": saved["digest"],
                            "prompt_sha256": req.get("prompt_sha256"),
                            "prompt_bytes": req.get("prompt_bytes"),
                            "prompt_sections": sections,
                            "skills": skills,
                        },
                    )

            surface_facts.enqueue_best_effort(_publish_standalone)
        native_mcp = None
        scope = None
        native_audit = None
        if mode in ("task-mcp", "workspace-task-mcp"):
            mcp_scope.check_available()
            try:
                if importlib.util.find_spec("mcp.server.stdio") is None:
                    raise ValueError("Task MCP requires a working mcp 2.3.0 installation; reinstall 'ergora[task-mcp]'")
            except (ImportError, ValueError) as error:
                raise ValueError("Task MCP requires a working mcp 2.3.0 installation; reinstall 'ergora[task-mcp]'") from error
            adapter = agent_backends.for_binding(document["binding"])
            scope = mcp_scope.freeze(
                saved, run_id, output.with_name(run_id + ".scope.json"), reference_input=True,
                external_artifacts=external_artifacts or None, repo_view=repo_view,
                max_response_bytes=adapter.max_task_mcp_response_bytes(),
            )
            scope.update({k: document[k] for k in ("scope_grant_sha256", "wall_grant_sha256", "native_input_sha256")
                          if k in document})
            active()
            document["task_mcp"] = {"scope": scope}
            run_records._store(state, document)
            native_audit = output.with_name(run_id + ".mcp-native.jsonl")
        document["status"] = "running"
        run_records._store(state, document)
        if workspace is not None:
            working = workspace
        elif mode == "text-only" and document["binding"]["tool"] == "antigravity-cli":
            working = output.with_name(run_id + ".cwd")
            working.mkdir(mode=0o700)
        else:
            working = _ensure_readonly_cwd(state.root)
        active()
        if record_lifecycle:
            document['invocation_entered'] = True
            run_records._store(state, document)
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
        tick = time.monotonic()
        if deadline is not None:
            left = wall_remaining()
            if left <= 0:
                raise _NativeWallExpired("Original native wall deadline expired")
            if not supervised:
                invoke_kwargs["deadline"] = min(deadline, time.monotonic() + left)
            # Preserve the explicit duration hint when the process also receives its absolute wall.
            if timeout is None or supervised or remaining is not None or "wall_reservation" in document:
                timeout = left
        else:
            left = timeout
        if inactivity_timeout is not None and timeout is not None:
            invoke_kwargs["inactivity_timeout"] = min(inactivity_timeout, timeout)
        clock = LeafClock.sample(left, tick, time.time())
        if scope is not None and native_audit is not None:
            native_mcp = task_mcp.launch(scope, native_audit, clock=clock)
        invocation_entered = True
        search_digest = scope["sha256"] if scope and "web_search" in document["policy"]["capabilities"]["task_mcp"]["tools"] else None
        with search_host.host(search_digest, env) as child_env:
            invoked = agents.invoke(document["binding"], document["role"], saved["prompt"], working, output,
                timeout, schema, codex_config=codex_config, mode=mode, task_mcp=native_mcp, env=child_env, codex_bin=codex_bin,
                supervised=supervised, leaf_clock=clock, **invoke_kwargs)
        start = invoked.pop('direct_child_start', None)
        document.update(invoked)
        if start is not None:
            receipt = {'binding': run_inspection._process_start_binding(document, saved['request']), 'observation': start}
            document.update(process_start_receipt=receipt, process_start_sha256=agent_sources.sha(receipt))
        delivery = {}
        rejected_json = document.get("failure_kind") == agents.INVALID_RESULT_JSON
        if mode in ("task-mcp", "workspace-task-mcp") and (document["status"] == "succeeded" or rejected_json):
            if native_audit is None or scope is None:
                raise RuntimeError("Succeeded task-mcp run requires native audit and frozen scope")
            document["task_mcp"]["native"] = mcp_audit.verify_native(
                native_audit, scope["sha256"], expected_tools=document["policy"]["capabilities"]["task_mcp"]["tools"])
            if mode == "task-mcp" and not rejected_json:
                delivery = _apply_native_coverage_validation(document, output, scope, native_audit)
                delivery["workspace_artifacts"] = (saved.get("leaf_envelope") or {}).get("workspace_artifacts")
        if document["status"] == "succeeded":
            _apply_post_validation(state, document, output, delivery, post_validate, saved,
                                   _trusted_report_envelope=_trusted_report_envelope)
        # A default wall does not change how the caller owns a STOP before native spawn.
        stopped_before_spawn = document["status"] == "cancelled" and document.get("returncode") is None
        if document["status"] not in ("timed_out", "cancelled") or (stopped_before_spawn and check_unstarted_stop):
            active()
    except _NativeWallExpired as error:
        document.update(status="timed_out", error=str(error))
        run_records._record_pre_launch_stage_timing(document, output, mode, error_kind=type(error).__name__)
    except (OSError, ValueError) as error:
        # A provider completion followed by an unreadable audit or result is indeterminate.
        uncertain = invocation_entered and document.get("status") == "succeeded"
        if document.get("failure_kind") == agents.INVALID_RESULT_JSON:
            # The audit error supersedes the syntax error. Only the latter permits format repair.
            for field in ("failure_kind", "failure_diagnostic", "rejected_result_sha256"):
                document.pop(field, None)
        document.update(status="unknown" if uncertain else "failed", error=agents.invocation_error(error))
        if not uncertain:
            run_records._record_pre_launch_stage_timing(document, output, mode, error_kind=type(error).__name__)
    except BaseException as error:
        # The native owner reports a confirmed cancellation. An interruption escaping its call leaves the effect unknown.
        if isinstance(error, KeyboardInterrupt) and (not invocation_entered or document['status'] != 'running'):
            document.update(status="cancelled", error="Agent preparation or invocation interrupted")
            run_records._record_pre_launch_stage_timing(document, output, mode)
        else:
            escaping = error
            document.update(status='unknown' if invocation_entered else 'failed', error=f'{type(error).__name__}: {agents.invocation_error(error)}')
            raise
    finally:
        if not invocation_entered:
            document.pop('invocation_entered', None)
        try:
            if record_lifecycle and not (output / 'process-cleanup.json').exists():
                descendants = process_tree.reap_children()
                cleanup = {'schema_version': 1, 'kind': 'composition-preparation-cleanup',
                           'owner': process_identity.identity(os.getpid()), 'descendants': descendants,
                           'remaining_children': Path(f'/proc/{os.getpid()}/task/{os.getpid()}/children').read_text().split()}
                run_records._publish_session_packet(output.with_name(run_id + '.preparation-cleanup'), {'record.json': agent_sources.encode(cleanup)})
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
            with run_records._preserve_escaping_error(escaping, 'Could not store original Agent outcome'):
                document["finished"] = now()
                run_records._store(state, document)
    return document
