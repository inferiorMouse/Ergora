"""Read original runs, process identities, telemetry and bounded output."""

import hashlib
import json
import math
import os
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, get_args

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
import ergora.definitions.workflows as workflow_definitions
import ergora.evidence.agent_sources as agent_sources
from ergora.agents.attempts import report_sources, run_admission
from ergora.agents.backend_adapters.base import TerminationReason
from ergora.agents.sessions import continuations, session_records
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.definitions.bundles import parse_json
from ergora.storage.assets import inventory_tree
from ergora.storage.state import State

_PROCESS_START_FIELDS = frozenset({'process_start_receipt', 'process_start_sha256'})
_RECENT_RUNS = "FROM agent_runs WHERE project=? ORDER BY rowid DESC LIMIT 100"


def recent_run_count(state: State, project_id: str) -> int:
    """Count the same window as runs() without decoding Agent documents during diagnosis."""
    state.project(project_id)
    with state.connect() as db:
        return db.execute(f"SELECT count(*) FROM (SELECT 1 {_RECENT_RUNS})", (project_id,)).fetchone()[0]


def runs(state: State, project_id: str) -> list[dict]:
    state.project(project_id)
    with state.connect() as db:
        return [json.loads(row[0]) for row in db.execute(f"SELECT document {_RECENT_RUNS}", (project_id,))]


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
        if (observation.keys() != {'process'} or not isinstance(process, dict) or not continuations._process_identity(process)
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
        if agent_sources.encode(asdict(current)) != raw:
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
        run_admission._validate_leaf_minimum(leaf, document.get('binding'), switch_ok)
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
    report_sources.project_observation(state, observed)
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
        document = session_records._observe_session_run(state, document)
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
