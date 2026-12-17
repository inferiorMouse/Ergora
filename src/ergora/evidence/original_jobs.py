"""Read original Temporal jobs and their registered filesystem receipts."""

import asyncio
import hashlib
import json
import sys
from datetime import timedelta
from pathlib import Path

from ergora.execution import verification
from ergora.stdio import emit_utf8
from ergora.storage.assets import canonical_sha256 as sha
from ergora.storage.assets import decode_record, read_raw
from ergora.storage.candidate_exports import CandidateRecords
from ergora.storage.file_exchange import FileAdapter, identifier


async def _read(project: dict, home: Path, source: dict) -> dict:
    from temporalio.client import Client

    records = CandidateRecords(project, home, source["task_id"])
    submission, started = records.submission()
    if source["run_id"] != started["run_id"]:
        raise ValueError("Select the original recorded submission run")
    client = await Client.connect("127.0.0.1:7233", namespace="default")
    handle = client.get_workflow_handle(records.workflow_id, run_id=started["run_id"], result_type=dict)
    timeout = timedelta(seconds=20)
    description = await handle.describe(rpc_timeout=timeout)
    if description.run_id != started["run_id"] or (await description.memo()).get("ergora.submission_sha256") != sha(submission):
        raise ValueError("Run does not match its original submission receipt")
    document = records.files["task.spec.json"]
    composed = "legacy_spec" in document
    adapter = _registered_adapter(records, composed)
    event_id = 0
    async for event in handle.fetch_history_events(page_size=100, rpc_timeout=timeout):
        event_id += 1
        if event.event_id != event_id:
            raise ValueError("Original run history is incomplete")
        if event_id == 1:
            attr = event.workflow_execution_started_event_attributes
            if not event.HasField("workflow_execution_started_event_attributes") or sha(await client.data_converter.decode(attr.input.payloads, [dict])) != sha([document]):
                raise ValueError("Original run input differs from its recorded creation")
        if not event.HasField("activity_task_scheduled_event_attributes"):
            continue
        scheduled = event.activity_task_scheduled_event_attributes
        if scheduled.activity_type.name != ("ergora_work_delivery_submit" if composed else "dev_submit"):
            continue
        context, = await client.data_converter.decode(scheduled.input.payloads, [dict])
        envelope = _scheduled_request(records, document, context)
        if event_id != source["event_id"]:
            continue
        return await _read_receipt(source, records, envelope, adapter)
    raise ValueError("Selected verification event is absent from the original history")


def _registered_adapter(records: CandidateRecords, composed: bool) -> FileAdapter:
    config = decode_record(read_raw(Path(records.execution["config_directory"]) / "adapter.json"))
    if any(Path(config[key]) != records.root / key for key in ("artifacts", "receipts", "requests", "approvals", "fences")):
        raise ValueError("Evidence adapter differs from the registered directories")
    if composed:
        config["requests"] += "-composition"
    return FileAdapter(config)


def _scheduled_request(records: CandidateRecords, document: dict, context: dict) -> dict:
    if (context["task_id"] != records.task_id or context["request_sha256"] != records.spec["request_sha256"]
            or context["profile_sha256"] != records.spec["profile_sha256"] or sha(context["spec"]) != sha(records.spec)
            or ("legacy_spec" in document and sha(context.get("admission")) != sha(document))):
        raise ValueError("Scheduled job differs from its original input")
    job_id = identifier(context["job_id"])
    return {"schema_version": 1, "job_id": job_id, "job_sha256": sha(context), "context": context}


async def _read_receipt(source, records, envelope, adapter):
    job_id = envelope["job_id"]
    relative = f"{records.task_id}/{job_id}.json"
    if sha(decode_record(read_raw(adapter.path("requests", relative), 4 * 1_048_576))) != sha(envelope):
        raise ValueError("Original request differs from the scheduled job")
    receipt = await adapter.poll({**envelope, "task_id": records.task_id})
    if receipt is None:
        raise ValueError("Original job receipt is unavailable")

    return _verified_result(source, records, envelope["context"], receipt, adapter)


def _verified_result(source, records, context, receipt, adapter):
    fixed = context["admission"]["verification"]
    candidate = source["candidate_sha"]
    actor = receipt["actor"]
    profile = records.spec["profile"]
    required_artifacts = set(profile["artifacts_by_stage"]["verify"])
    if (context["stage"] != "verify" or context["expected_candidate_sha"] != candidate or receipt["candidate_sha"] != candidate
            or sha(receipt) != source["receipt_sha256"] or receipt["state"] != "SUCCEEDED" or actor["kind"] != "ci"
            or actor["role"] != profile.get("roles", {}).get("verify", "verifier") or actor["id"] in context["author_ids"] or actor["session_id"] in context["author_sessions"]
            or not required_artifacts <= {item["name"] for item in receipt["artifacts"]}
            or not set(profile["required_checks"]) <= {c["id"] for c in receipt["checks"]}
            or any(c["status"] != "pass" for c in receipt["checks"])):
        raise ValueError("Original verification receipt differs from its candidate, verifier or checks")
    artifact, = (item for item in receipt["artifacts"] if item["name"] == "check-results")
    raw = read_raw(adapter.path("artifacts", artifact["path"]), verification.ARTIFACT_BYTES)
    subject = verification.job_subject(context["admission"], {"job_id": receipt["job_id"], "job_sha256": sha(context),
                                                              "context": context}, records.root)
    if hashlib.sha256(raw).hexdigest() != artifact["sha256"]:
        raise ValueError("Original verification artifact changed")
    verification.read_report(raw, fixed, subject, process_root=records.root / "processes")
    return {**source, "project": fixed["project"], "project_revision": fixed["project_revision"],
            "check_results_sha256": artifact["sha256"], "fixed_check_ids": sorted(fixed["checks"]), "status": "validated"}


def main() -> None:
    request = json.load(sys.stdin)
    result = asyncio.run(asyncio.wait_for(_read(request["project"], Path(request["control_home"]), request["source"]),
                                          timeout=request["timeout"]))
    emit_utf8(json.dumps(result, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
