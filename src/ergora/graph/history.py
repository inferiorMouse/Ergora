"""Read existing task graph receipts and authenticate hints to recheck their original job."""

import asyncio
import time

from ergora.graph import receipt_fields, signed_notice
from ergora.graph.acceptance_projection import verified_readback_resource_releases
from ergora.graph.receipts import CampaignFiles, read_external_notice_payload
from ergora.runtime.fixed_checks import original_check_evidence
from ergora.storage.assets import canonical_sha256
from ergora.storage.state import State, file_lock


def inspect(home, project, identifier, *, online=False):
    files = CampaignFiles(home, project, identifier)
    opening, attempt, result = files.load()
    if opening is None:
        raise ValueError("Original graph intent was not found")
    stop = files.load_stop(opening, attempt, result)
    response = {"project": project, "selection": identifier, "opening": opening, "attempt": attempt,
                "start_result": result, "stop": stop, "runtime_status": "not_queried"}
    if online:
        if attempt is None:
            raise ValueError("Original graph has no start attempt to reconcile")
        response["original_history"] = asyncio.run(_read_history(files, opening, attempt, result, stop))
        response["runtime_status"] = "queried"
    return response


async def _read_history(files, opening, attempt, result, stop):
    try:
        from temporalio.client import Client

        from ergora.graph import temporal_runs, temporal_tasks
    except ImportError as error:
        raise ValueError("Original Temporal history requires the temporalio SDK (1.34.0)") from error
    service = opening["scheduler"]
    async with asyncio.timeout(30):
        client = await Client.connect(service["address"], namespace=service["namespace"])
        if result is None:
            handle, description = await temporal_runs.original(client, opening, attempt, None)
        else:
            handle, description, _ = await temporal_runs.current(client, files, opening, attempt, result["run_id"])
        first_run = result["run_id"] if result else handle.run_id
        _, commands = files.load_checks(opening, attempt, first_run)
        handles = {first_run: client.get_workflow_handle(opening["workflow_id"], run_id=first_run), handle.run_id: handle}
        if any(command["intent"]["run_id"] not in handles for command in commands):
            raise ValueError("Saved readback refers to an unverified successor")
        checks = {}
        for run_id, pinned in handles.items():
            selected = [command for command in commands if command["intent"]["run_id"] == run_id]
            checks[run_id] = await temporal_tasks.read_task_history(client, pinned, opening, selected, start_attempt=attempt)
        observed, completion, *_ = checks[handle.run_id]
        verified = {cmd["intent"]["task_id"]: observed[cmd["attempt"]["update_id"]]["receipt"]
                    for cmd in commands if cmd["intent"]["run_id"] == handle.run_id
                    and cmd["intent"]["operation"] != "wait_check"
                    and observed.get(cmd["attempt"]["update_id"], {}).get("status") == "verified"
                    and observed[cmd["attempt"]["update_id"]].get("receipt") is not None}
        releases = verified_readback_resource_releases(receipt_fields.readback_task(opening),
                    {"status": "available", **completion} if isinstance(completion, dict) else None)
        try:
            receipt_fields.require_check_project(State(files.home, read_only=True), opening)
        except ValueError:
            revoked = True
        else:
            revoked = False
        updates, _, projection = await temporal_runs.read_acceptance_history(
            client, handle, opening, canonical_sha256(attempt), stop_requested=stop[0] is not None,
            expired=time.time() >= opening["plan"]["limits"]["expires_at"], authority_revoked=revoked,
            verified_resource_releases=releases, observed_receipts=verified or None)
        return {"run_id": handle.run_id, "status": description.status.name, "checks": checks,
                "acceptance_updates": updates, "acceptance": projection}


def recheck_notice(state, files, payload, signature, observe):
    opening, attempt, result = files.load()
    if result is None:
        raise ValueError("A signed notice requires a verified original graph start")
    task = receipt_fields.readback_task(opening)
    if task is None or "github_actions_notice" not in task:
        raise ValueError("No signed notice source selected by the original plan")
    digest = signed_notice.authenticate(task["github_actions_notice"], read_external_notice_payload(payload), signature)
    cutoff = min(opening["plan"]["limits"]["expires_at"], task["readback"]["due_at"])

    def stopped():
        return time.time() >= cutoff or files.load_stop(opening, attempt, result)[0] is not None

    with file_lock(files.lock):
        if stopped() or files.load() != (opening, attempt, result):
            raise ValueError("Original graph read grant stopped, expired or changed")
        receipt_fields.require_check_project(state, opening)
    source = task["source"]
    observation = observe(state, opening["project"], source["operation_id"], job_sha256=source["job_sha256"],
                          verify_pending=True, deadline=time.monotonic() + max(0., cutoff - time.time()),
                          stop_requested=stopped)
    if stopped():
        raise ValueError("Original graph read grant stopped or expired during observation")
    evidence, job = original_check_evidence(opening, task, observation)
    return {"run_id": result["run_id"], "task_id": task["task_id"], "notice_sha256": digest,
            "original_evidence_sha256": evidence, "job": job, "read_only": True}
