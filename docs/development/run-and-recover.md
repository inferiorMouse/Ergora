# Run registered fixed checks on an exported candidate

English · [简体中文](../zh-CN/development/run-and-recover.md) · [Documentation](../README.md)

Use the original project registration and control home. Obtain the task ID, run ID, exact commit and export intent digest from the saved export journal. Authorization corroborates them against the recorded creation, submission and export, and the local Git object.

Freeze a complete review manifest and retain its `digest`. Select the exact reviewer instance from that manifest. Its immediate workflow must have one read-only reviewer and an all-join that returns its result. The reviewer must receive the original task and have read access to the packet paths. For a graph-gated review, follow the [fixed-check workflow contract](../definitions/workflows/compose.md#gate-an-advisory-review-on-a-completed-fixed-check).

Save the following fields in `candidate-check.json`, replacing placeholders with the original values and absolute packet and manifest directory paths. Set integer allowances with `1 <= cleanup_seconds < wall_seconds <= 3600`. Cleanup is reserved within the wall allowance.

```json
{
  "task_id": "SOURCE_TASK_ID",
  "run_id": "SOURCE_RUN_ID",
  "candidate_sha": "CANDIDATE_SHA",
  "export_intent_sha256": "EXPORT_INTENT_SHA256",
  "verification_sha256": "VERIFICATION_SHA256",
  "packet": "/absolute/path/to/review-packet",
  "packet_sha256": "PACKET_SHA256",
  "manifest": "/absolute/path/to/review-manifest",
  "manifest_digest": "MANIFEST_DIGEST",
  "instance": "root/correctness/review",
  "wall_seconds": 300,
  "cleanup_seconds": 20
}
```

Review the exact request bytes. Hash that file and explicitly confirm one stable operation ID.

```bash
REQUEST_SHA256=$(sha256sum ./candidate-check.json | cut -d ' ' -f 1)
ergora workflow plumbing candidate-check authorize PROJECT OPERATION_ID --request ./candidate-check.json \
  --request-sha256 "$REQUEST_SHA256" --revision CURRENT_REVISION --confirm
ergora workflow plumbing candidate-check status PROJECT OPERATION_ID
```

The registered executor watcher can consume the saved request. Direct execution uses the same executor lock. For single-request mode, set `JOB_ID` to the returned `job_id` and `EXECUTION_STATE` to `registration.definition.execution.state_directory` from `ergora project show PROJECT --raw`. Use the saved envelope in place.

```bash
ergora workflow plumbing candidate-check worker PROJECT \
  --request "$EXECUTION_STATE/requests/fixed-candidate-check/${JOB_ID%-*}/$JOB_ID.json"
```

After a lost reply, use `ergora workflow plumbing candidate-check status` with the same operation ID to read its original Job. Supply its returned SHA256 to pin subsequent reads or request a stop.

```bash
ergora workflow plumbing candidate-check status PROJECT OPERATION_ID --job-sha256 JOB_SHA256
ergora workflow plumbing candidate-check stop PROJECT OPERATION_ID --job-sha256 JOB_SHA256 --confirm
```

A stop fences only that check Job. `stop_requested` records the fence. The final checker launch and successful terminal publication use the same scoped admission gate. When the original clock is unusable before work, a durable `body_started: false` observation supports finalizing that original refusal without resubmitting a checker or claiming descendant cleanup. If an original checker terminal is missing, the Job can remain `unknown` even with `outer_cleanup_confirmed: true`. Repeating an existing operation ID with the identical authorization only reads the original records, including `request_not_observed` if its saved permit has no visible request. The original attempt and clock still apply.

A verified terminal receipt supplies `receipt_sha256`. When present, `fixed_results_sha256` identifies the report of registered fixed checks, observations and comparisons for the candidate. The separate Job covers fixed checks only. The source task's formal verification, review and candidate release retain their original evidence and authority.
