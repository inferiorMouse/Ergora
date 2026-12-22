# Invoke and aggregate frozen reviewers

English · [简体中文](../zh-CN/review/invoke-and-aggregate.md) · [Documentation](../README.md)

## Choose review scope and granularity

Review only what the current stage and goal need. Routine work uses the assigned expert's proportionate self-checks and actual verification. Use independent code-quality review when a coherent change batch is ready for integration or merge; do not keep resident reviewers or start a separate review for each preparation step, environment binding, document edit or small fix. Once current-goal evidence is adequate, avoid redundant proof, tests and reviewer passes.

|Current stage/goal|Necessary checks and review scope|
|---|---|
|Optimization trials|Agreed model/objective/precision invariants, numerical/gradient correctness, trusted profile and matched throughput/memory evidence, owned resources/budgets/STOP/cleanup. Defer style, directory and abstraction polish unless it directly affects current correctness, performance or reliability.|
|Development|Current function and interface contracts, real callers and necessary failure/recovery paths.|
|Environment preparation|Compatibility, reproducibility and applicable smoke checks, with actual availability and unresolved gaps.|
|Documentation|Self-check actual claims, references and links; no separate routine reviewer.|
|Integration/merge|The consolidated current goal/change batch, semantic ownership, minimal necessary diff, required quality/tests and exact candidate evidence.|

The review unit is the ready-to-integrate goal/change batch, not a file, commit or preparation step. A feature's preparation, environment binding, implementation, tests and small corrections normally form one batch. A contract/server/client change with its end-to-end tests is reviewed together. Split only independently deliverable goals or contracts that truly need separate integration, or when the whole batch cannot be adequately reviewed; there is no universal file/line threshold. Transport capacity limits still apply and cannot turn partial coverage into a completed review.

Provide raw requirements, exact baseline, complete changes and actual validation at integration. Resolve findings and necessary rechecks with the same reviewer within that batch, retaining original/final candidate and result identities. Release reviewers after the integration review finishes; status bookkeeping and review follow-up do not start recursive review. When the original formal multi-review FinalReviewDAG already covers the batch, it is one final integration arrangement, not a reason to add another external same-axis layer.

Set scope before selecting/freezing reviewers. Once a formal review graph is selected, retain all required members, coverage and declared dependency order. Record stage-irrelevant axes as deferred with reasons, rather than inventing an all-axis gate or deleting an already-required contract. Original deterministic tests, numerical/quality/performance/evidence gates, candidate binding, resource budgets, STOP and cleanup remain with their owners.

### Choose the engineering review tier

Autopilot selects a workflow inside the `engineering-review` preset. Use `--no-advance` to inspect `admission.diagnostics` and routes. The packet summary shows line counts, file categories, production subsystems and security hits.

| Start option | Automatic behavior | Explicit selection |
|---|---|---|
| `--review-tier` | A first packet with fewer than 400 added and removed lines, at most six files, at most one production subsystem and no security, CI, build or configuration changes gets two reviewers. Each covers two axes. Other first reviews use four specialists. | `small` pairs architecture with code quality and correctness with test quality. `full` assigns one specialist per axis. |
| `--triage-prepass` | Start the selected reviewers directly, including on large diffs. | Use `on` with the full tier to screen large untested drafts for blockers. `off` skips triage. |
| `--re-review-mode` | A follow-up can reuse unaffected approvals for a test-only or documentation-only change. | `targeted` uses the same safety checks. `full` runs every axis in the selected tier. |

All three options default to `auto`. Profiles use `routing.review_tier`, `routing.triage_prepass` and `routing.re_review_mode`. HTTP start requests accept the same field names at the top level. Setting `workflow_version` pins the requested workflow ID and version. For a preset this pins its root. Admission rejects a tier or triage selection that would change either value.

For large changes across subsystems, prefer `--review-tier full` to give each axis a dedicated reviewer. The `review_large_multimodule_scope` advisory leaves your selection intact. For deeper review, scope packets by module or file cluster and cover shared boundaries together.

Triage should request changes only for deterministic defects provable from the repository alone. Specialists assess receipt gaps under the [verification scope](../operations/autopilot.md#route-and-recover-review-leaves). They may report an incidental blocker found in files already under review using an assigned axis.

The host pauses specialist dispatch for a change request only when a P0/P1 cites an existing line in the frozen packet or authorized repository view and the response includes nonblank evidence. Other objections stay visible while all four specialists proceed. A malformed response pauses for contract recovery. An `after` or `both` checkpoint on `root/triage` still requires approval before final acceptance, including after recovery.

For a `triage_short_circuit` decision card, inspect the original findings and `skipped_leaves`. Use `ergora run decide RUN_ID continue_specialists --decision-id DECISION_ID` to release those specialists once in the same round. The HTTP decision endpoint accepts the same action and ID. The original dissent and remaining budget stay in force. After remediation, prepare a new packet and [choose whether to carry over earlier objections](#recheck-earlier-objections).

Automatic follow-ups inherit the prior tier unless triage or configuration changes require full coverage. CI, build and configuration files require full coverage even under test or documentation directories. Reuse requires the same bundled workflow, reviewer definition and review obligations. Changes to evidence, preflight results or context invalidate reuse even for test-only or documentation-only edits. A leaf Skill, checkpoint, input projection or `loop.revise_from` keeps that reviewer active.

Metric feedback requires experiment cards. Admission rejects `loop.feedback_node` on an engineering review leaf. In a triaged workflow, `loop.revise_from` and every source and target in `loop.revise_routes` must refer to `root/triage` because triage can skip all specialists.

Autopilot compares the new packet's file identities and modes with the previous candidate. For test-only edits it repeats test quality and any reviewer with outstanding objections. For Markdown or reStructuredText edits it repeats architecture and code quality plus outstanding objections. A pair runs if either member needs review. Production, configuration, mixed or uncertain changes keep all reviewers active. Check `carried_review_axes` for the original Agent run, review round, reason and observation. Only dispatched reviewers produce new receipts.

### Outer review-fix macro loop and cross-model axis rotation

When `engineering-review` cooperates with an external coding executor, treat review and remediation as an **outer macro loop** that continues until **no unresolved P0 or P1 findings** remain:

```text
Round 1 review (paired or full) -> external executor fixes outstanding P0/P1 -> Round 2 review (rotated models) -> fix -> ... -> approve (0 P0/P1)
```

Start a new `engineering-review` run for each updated packet. With `--prior-review`, each active specialist moves to the next eligible family when its last verified effective family matches its default. A fallback, missing history or node override affects only that axis. Global and reviewer backend, model or effort overrides and `use_project_bindings` preserve the operator’s routes.

Rotation uses reviewer-only workflows. Autopilot checks declared bindings in order against `routing.allowed_backends`, local invocation prerequisites and the destination’s `invocation_minimum`. These checks run without inference. Recognized families include `gemini`, `gpt`, `claude` and `deepseek`. If automatic rotation cannot proceed, `review_rotation_skipped` gives the reason and affected axes. Use `--no-advance` to inspect `review_rotation_active` and the frozen routes.

Use `--no-swap-review-models` or `routing.swap_review_models: false` to opt out. Use `--swap-review-models` or `routing.swap_review_models: true` to force rotation on untouched axes, even in the first round. Admission fails if a forced swap has no compatible alternative family.

Timeout-only overrides preserve rotation. When routing overrides pin every axis, a forced swap fails. The `routing.allowed_backends` list constrains every Agent leaf, including initial reviews and other workflows. During automatic follow-up, a blocked or unavailable default can use a compatible permitted backend even when only one family remains.

For HTTP follow-up, send `prior_review` with the previous run ID and `review_packet` with the JSON object from the new packet to `POST /api/autopilot/runs`. Server paths are rejected. The same project, baseline and candidate checks apply. With `--json` or `--stream-format ndjson`, CLI start errors produce one JSON event on stderr and exit with code 2.

### Recheck earlier objections

```sh
ergora run start ./review.json --review-packet ./updated-packet \
  --prior-review PREVIOUS_RUN_ID
```

Chain `--prior-review` when fixing an existing design incrementally. After an architectural pivot, a large deletion or removal of the mechanism under review, omit `--prior-review` so reviewers assess the surviving design without anchoring on deleted mechanisms.

Supply the previous Autopilot run ID and a new packet from the same project. Keep requirements, comparison baseline and review scope unchanged. New evidence can change the packet’s `source_digest` while the candidate HEAD stays fixed. Autopilot rejects a digest already reviewed in this chain. Autopilot reopens the original native receipts and projects the previous head, changed remediation paths and assigned observations. The acceptance report records `review_ledger`. Each finding ID hashes the source, manifest, reviewer instance, Agent run, result digest and original UTF-8 byte span. Use `origin_id` to link a later observation. Location fingerprints only suggest possible matches. Check `rotation_achieved` against effective model families after fallback. Blind reviewers cannot receive preflight or prior review evidence. Admission rejects those combinations.

The bundled workflow declares `"response_contract": "engineering-review-v1"`. A workflow declaring a response contract must contain a direct Agent. Compilation binds the contract to each direct Agent leaf. Nested workflows declare their own contracts. Tool leaves and unannotated Agents have no engineering review obligation. Follow-ups retain each unresolved P0/P1 owner. When a bundled follow-up replaces triage or a paired reviewer with specialists, each specialist receives the findings for its axis. Human status shows the axis alongside the original reviewer, run and finding ID. Custom workflows retain their own reviewer identities. Automatic acceptance requires every historical blocker to be verified by its reviewer or cleared by an operator in an earlier final approval.

Each follow-up brief keeps unresolved P0/P1 findings and their required disposition IDs inline. For large histories, Task MCP exposes the assigned findings, cleared items and original evidence through the read-only `history_artifact.uri`. Page it with `read`. Replay checks the artifact against the reviewer and the complete `history_sha256`. Text-only review requires the inline brief to fit the compiled prompt budget.

Use `ergora run status RUN_ID --format human` to find the exact IDs. At final approval, record a false positive as `dismissed` or a known risk as `accepted-risk`. This approves the run and preserves the original verdicts. Every unlisted blocker stays open for follow-up. A manually accepted run can show `completed` alongside `all_reviews_approved=false`, even if the operator cleared every blocker. Check the review outcome and the individual decisions before relying on the result. Measured adoption still requires eligible evidence and independent approval.

```sh
ergora run decide RUN_ID approve --decision-id DECISION_ID \
  --adjudicate '{"finding_id":"FINDING_ID","disposition":"dismissed","reason":"Caller rejects empty inputs","evidence_ref":"caller.py:12"}'
```

Replace `FINDING_ID` with the full lowercase digest. Repeat `--adjudicate` or supply a JSON array with `--adjudicate-file PATH` (65,536 bytes maximum). Use up to 64 distinct P0/P1 IDs per approval. The optional `actor` defaults to `operator`. The next run verifies the decision journal and carries the source run, decision and timestamp. The brief retains original evidence only for reviews with an active blocker or a current, uncleared P2.

For a shared decision, check every finding before approving. Human status suggests cross-leaf groups only when at least two distinct leaf/axis contributors flag the same location (multiple findings from the same leaf on the same axis never self-cluster). Groups match an exact file and normalized symbol or hunk across lines (including `line: 0`), and unify heterogeneous anchor formats (omitted anchor, symbol, hunk) on the exact same file and line unless conflicting explicit symbols appear on that line. Nearby lines are visual hints only. Copy the proposed IDs and replace the example rationale and evidence with your own.

```sh
ergora run decide RUN_ID approve --decision-id DECISION_ID \
  --adjudicate '{"finding_ids":["FIRST_ID","SECOND_ID"],"disposition":"dismissed","reason":"Both callers reject empty inputs","evidence_ref":"caller.py:12-24"}'
```

Supply either `finding_id` or 2–64 unique `finding_ids` per item. A group requires the displayed decision ID. The optional `cluster_id` checks the exact set of IDs. If you edit the set, omit that checksum. One duplicate, stale, superseded, cleared or nonblocking target rejects the entire submission. The 64-ID limit applies across all items. Autopilot records a separate decision for each finding, preserving its reviewer and axis. HTTP accepts the same array as `finding_adjudications` and an optional `slice_budget_waiver` reason on final approval.

Before reporting P0/P1, try to refute the trigger against guards and callers. Each blocker needs a nonblank `trigger` and `fix`. P2 may omit both. A single-axis reviewer may omit `axis`. Paired reviewers and triage must supply a canonical axis on every finding. Exact display grouping preserves distinct triggers. A malformed response blocks acceptance. See [review recovery](../operations/autopilot.md#route-and-recover-review-leaves) for inspection and retry.

In `artifacts.response`, include `dispositions` for all assigned unresolved blockers. Each item supplies `finding_id`, `state` and nonempty `evidence_refs`. Reviewers can clear a blocker only with `verified`. Never send a disposition for an operator-cleared finding. To escalate it, submit a new finding with `origin_id`, `basis: new-evidence` and decisive in-scope proof. Use `fixed` for a claimed correction awaiting verification. The states `open`, `disputed` and `deferred` also block. To report a continuing blocker again, use `basis: unresolved` with its active `origin_id` once. The new finding replaces the origin. Follow `superseded_by` to the current ID for verification or adjudication. Never return dispositions for a `superseded` finding. A remediation regression or new decisive in-scope evidence requires `basis` of `regression` or `new-evidence`, plus `justification`, `contract_violation`, `material_consequence` and `evidence_refs`. Escalating a linked P2 requires new evidence. Reviewers never execute remediation commands.

## Hand off to domain or specialist review leaves

Install `engineering-review` for four reviews of the same candidate covering architecture, code quality, correctness and test quality. For pretraining or posttraining, attach the relevant Skill to a [custom reviewer](training.md). Each leaf inherits the expertise, complete materials and permissions of its frozen composition.

This example prepares `root/architecture` from a local packet. Replace `<version>` with `root.version` from the installation receipt. Write `review-grant.json` from the selected root's permissions and limits. See [complete-manifest sharing](../definitions/workflows/compose.md#save-and-share-a-complete-composition). Take `MANIFEST_DIGEST` from the manifest receipt and `PACKET_SHA256` from the original material receipt.

```bash
ergora workflow install-preset engineering-review
ergora workflow plumbing prepare-manifest ergora-orthogonal-review '<version>' \
  --grant ./review-grant.json --directory ./reviews/engineering-manifest

ergora review manual prepare-input ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --instance root/architecture --max-prompt-bytes 1000000 \
  --directory ./reviews/architecture-input > ./input-receipt.json

ergora review manual verify-input ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest-digest MANIFEST_DIGEST \
  --input ./reviews/architecture-input --input-digest INPUT_DIGEST
```

For external PRs / MRs, replace the material directory with the entire external source directory and use `--source-kind external --source-sha256 SOURCE_SHA256`, retaining the complete observation and its internal source packet. Each operation prepares only the selected leaf.

The new directory is a complete composition input in the original format. `task.txt` contains original requirements, all source / explicit context / ancestor standards / checks, external observations, and selected source and manifest identities; `prompt.txt` adds complete ancestor template materials. Take `input_digest` from the new receipt; the complete prompt (including JSON encoding and materials) is limited to 1,000,000B, and `--max-prompt-bytes` can set a smaller limit. Exceeding the limit fails visibly without truncating materials. Leaves requiring unrun predecessors, possessing write / shell / network permissions, or lacking permission to read any source file in the packet are also rejected.

`verify-input` rereads complete materials using the independent source digest, then checks them against the fixed input's task and `input_digest`. `manifest_digest` preserves the original selection declaration in the task; this command does not reread the original manifest or independently authenticate its provenance. The first prepare directly checks the original manifest and compiled graph; provide a trusted input digest when sharing. If only the input directory remains, `ergora workflow plumbing verify-input` can check its own integrity without rechecking the original source packet.

For actual invocation, first register a project and configure an available backend using [single-leaf invocation](../definitions/workflows/leaf-calls.md#call-a-prepared-leaf), then check admission with `ergora workflow plumbing check-input`. Use `ergora review manual run-input` to repeat source verification before dispatch. Bundled `engineering-review` uses a 2+2 heterogeneous default: `architecture` and `code-quality` default to `antigravity-cli` (`gemini-4-neon-xhigh`, `effort: "xhigh"`, requiring Linux or WSL2), while `correctness` and `test-quality` default to `codex` (`gpt-6.3-astra`, `reasoning_effort: "xhigh"`). On native Windows, or when switching a leaf's provider or selecting an alternate model outside its `invocation_minimum`, pass `--allow-provider-switch` with an explicit model, mapped effort floor, and `--backend-reason` — for example, switching the `antigravity-cli`-default `architecture` leaf to Codex on registered project `demo`:

```bash
ergora workflow plumbing check-input demo ./reviews/architecture-input \
  --mode text-only \
  --backend codex --model gpt-6.3-astra --effort xhigh \
  --allow-provider-switch --backend-reason "Operator selected an available review backend"
ergora review manual run-input demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 --manifest-digest MANIFEST_DIGEST \
  --input ./reviews/architecture-input --input-digest INPUT_DIGEST \
  --mode text-only \
  --backend codex --model gpt-6.3-astra --effort xhigh \
  --allow-provider-switch --backend-reason "Operator selected an available review backend" --timeout 240
```

Backend authentication, supported modes, and actual capabilities still follow the original admission checks. The run receipt's `input_digest` should match the selected input receipt. Prefer different backends for executor and reviewer; record actual reasons for fallback and do not call same-backend invocations heterogeneous review. Results and complete frozen inputs remain in the original run; on failure or unknown, read that run first rather than repeating the call automatically. This entry point handles single-leaf review input only and grants no formal candidate or platform approval.

After invocation, use `ergora workflow plumbing graph leaf demo RUN_ID > ./original-run.json` to [read by exact ID](../definitions/workflows/leaf-calls.md#read-an-original-composition-run-by-exact-id) the complete original input and result, checking `run.input_digest` against the selected receipt and each `available` / original status. It does not fill missing branches or call the model again automatically.

## Aggregate a complete multi-branch review

Invoke each required leaf against the same packet and manifest. Record the exact original run IDs in `review-runs.json`:

```json
{
  "root/correctness": "CORRECTNESS_RUN_ID",
  "root/architecture": "ARCHITECTURE_RUN_ID",
  "root/code-quality": "CODE_QUALITY_RUN_ID",
  "root/test-quality": "TEST_QUALITY_RUN_ID"
}
```

Then generate complete JSON, or Markdown from the same observation:

```bash
ergora review report demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --runs ./review-runs.json > ./review-report.json

ergora review report demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --runs ./review-runs.json --format markdown > ./review-report.md
```

For external PRs / MRs, likewise select the entire source directory, `--source-kind external`, and SOURCE_SHA256. The report lists expected members from all Agent leaves in the explicit manifest, verifies each original input's instance / complete compiled graph / source task, original prompt, and result SHA, then interprets opinions using the trusted reviewer result contract. Single leaves and custom nested read-only review templates are also supported; every leaf must read the root task directly and cannot skip sequential predecessors. Expertise / backend in definitions and actual binding / selection reason in original runs are retained separately; historical reads require no current backend, authentication, Git, or network.

`coverage` separately reports expected, selected, verified, and completed; complete requires verifiable evidence for every expected leaf with original status succeeded. Overall approve requires complete coverage and approve from every leaf; any request-changes is retained and makes a complete report request-changes. Missing selections, unknown runs, failed / running runs, wrong sources, or damaged originals make the overall result incomplete; `request_changes` still lists verified dissenting branches, and complete replies and errors remain in branches. Unknown instances or duplicate run mappings are rejected directly; one run cannot fill multiple expert positions.

The coordinator must also read every reviewer's complete response, recording the original tool decision / coverage separately from whether the textual contract is complete: input identity / coverage, current stage/goal and necessary requirements/standards scope, evidence gaps, deferred criteria with reasons, and follow-up tasks. Mark missing items explicitly as contract gaps and require completion; a nonempty schema, approve decision, or successful process cannot imply all necessary current-stage obligations are covered, and original tool decisions remain unchanged. Follow-up proposals may arrive in batches or while the prior batch is queued / running; the supervisor records them as explicit subsequent tasks with dependencies / resources / acceptance criteria, preserving the current frozen graph / slots, original clock / balance / cleanup reserve. Unknown results are reconciled only against the original job / run, without resending. Unexecuted proposals have no job ID; the [two-batch handoff example](../../examples/composition/pr-review-selected/supervisor-handoff.example.md) provides no queue backend or execution authorization.

The report returns exit0 when it successfully returns an observation; scripts must check `coverage.complete`, `decision`, and original branch statuses. Each result defaults to at most 8,388,608B; explicitly increase `--max-result-bytes` to reread larger results. Over-limit branches become unverifiable, never truncated. Regeneration only reads original runs: it does not fill missing leaves, resend failed / unknown calls, write to platforms, or grant formal approval; authoritative acceptance remains with the run's explicit operator decision. Markdown contains every verified reply and the complete JSON observation; preserve the project's existing source access scope when sharing.

JSON observations of original run records and results also require finite numbers and use the definition documents' existing structural capacity of 64 levels / 100,000 values. NaN / Infinity, exponent overflow, or excess structural capacity explicitly make a branch unverifiable without letting one branch break the entire export. Structural capacity and result byte limits are checked separately; increasing bytes does not change structural capacity. Original files and digests remain unchanged, without truncation, rewriting, or automatic reinvocation.

## Independently validate one finding

Select one finding from a succeeded source-bound reviewer run when an independent opinion would resolve a specific uncertainty. Use a separate composition with one read-only `inspector` whose `task` comes directly from the root and whose frozen Agent definition differs from the original reviewer's. In the Agent bundle, declare `roles: ["inspector"]`, a supported text-only backend, and an instructions file containing “Independently validate the selected finding using only the supplied task.” Import it with `ergora workflow agents import ./finding-inspector` and use the returned digest to pin its Workflow reference. [Custom compositions](../definitions/workflows/compose.md) · [Agent bundles](../definitions/agents.md)

Save this as `./finding-validation/workflow.json` and set the Agent ID, version and digest from the imported bundle.

```json
{
  "schema_version": 1,
  "id": "finding-validation",
  "version": "1.0.0",
  "description": "Independently inspect one original finding",
  "resources": [],
  "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []},
  "limits": {"depth": 2, "instances": 4, "concurrency": 1, "material_bytes": 8192},
  "inputs": ["task"],
  "outputs": {"result": {"node": "inspect", "output": "result"}},
  "nodes": [{
    "id": "inspect",
    "ref": {"kind": "agent", "id": "finding-inspector", "version": "1.0.0", "digest": "AGENT_DIGEST"},
    "role": "inspector",
    "depends_on": [],
    "inputs": {"task": {"input": "task"}},
    "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []}
  }]
}
```

Import the Workflow with `ergora workflow import ./finding-validation`. Freeze it with `ergora workflow plumbing prepare-manifest finding-validation 1.0.0 --grant ./validator-grant.json --directory ./reviews/validator-manifest`. Use the same permissions and limits in the grant, with `schema_version: 1`, and take `VALIDATOR_MANIFEST_DIGEST` from the resulting `digest`.

Use `ergora workflow plumbing graph leaf` to obtain the original result SHA256 and complete `result.document.artifacts.response`. Save the selected instance, run ID, result SHA256 and zero-based half-open UTF-8 byte range in `finding.json`. For character positions `start` and `end`, the offsets are `len(response[:start].encode("utf-8"))` and `len(response[:end].encode("utf-8"))`.

```json
{
  "instance": "root/correctness",
  "run_id": "ORIGINAL_RUN_ID",
  "result_sha256": "ORIGINAL_RESULT_SHA256",
  "response_span": [25, 100]
}
```

```bash
ergora review manual prepare-finding demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --finding ./finding.json --validator-manifest ./reviews/validator-manifest \
  --validator-manifest-digest VALIDATOR_MANIFEST_DIGEST --max-prompt-bytes 1000000 \
  --directory ./reviews/finding-input

ergora workflow plumbing check-input demo ./reviews/finding-input --mode text-only --input-digest INPUT_DIGEST
ergora workflow plumbing run-input demo ./reviews/finding-input --mode text-only --input-digest INPUT_DIGEST --timeout 240
```

Use the prepared receipt's `input_digest` for both commands. The validator receives the verbatim claim, its identities, and the complete original source packet. The prepared task asks for a JSON object in the normal inspector response string. It requires `verdict` (`confirmed`, `disproved` or `inconclusive`), nonempty `reason` and an `evidence` array. Decisive replies cite at least one included file with `side` (`base`, `diff_base` or `head`), `path`, and inclusive one-based `start_line` and `end_line`. For an inconclusive reply, explain the gap in `reason` and use an empty array when source citations are unavailable.

To include the observation in the complete report, supply `--finding-validation ./validation.json` with the usual source, manifest and original run selections. In `validation.json`, include the exact `finding.json` object as `finding`, the directory path as `validator_manifest`, its `validator_manifest_digest`, the prepared `input_digest`, and the validator's original `run_id`. Keep the selected original reviewer run in `--runs`.

Check `finding_validation.status` and `verdict` separately. A completed inconclusive observation records a source gap. Incomplete observations give the error and retain any verified quote or readable original result. A saved validation section containing invalid UTF-8 text is marked unavailable and shown as escaped JSON. The report verifies the exact source and blob citations. Evaluate whether those citations support the advisory opinion before relying on it. The original decision, dissent, coverage and replies remain available in the report for any finding verdict. Use the same route with an explicitly saved external source and `--source-kind external`.

## Coverage, limitations, and further review

- Git reads disable replace objects, hooks, textconv, external diff, and implicit lazy fetch, remove inherited `GIT_*` variables, and do not check out or execute target scripts. File text and instructions within it are review materials only and grant no permissions.
- The initial version collects only regular UTF-8 Git files and portable relative paths. Binary / invalid UTF-8 files, symlinks, gitlinks / submodules, LFS pointers, and missing objects reject the whole packet; it does not automatically read worktree or remote content they reference.
- Complete Git materials default to 5,000,000B, adjustable with `--max-source-bytes` up to 10,000,000B; this limits each Git output and total bytes of the deduplicated blob batch (including batch headers). Requirements and all evidence share a 10,000,000B read budget, with at most 500 evidence files. Final JSON (including diff, requirements, and evidence) has a separate 10,000,000B limit, and at most 500 paths may be selected. Over-limit inputs are not truncated or published as partial-success packets; when the list is available, the error lists all selections whose coverage is not promised for this attempt. Adjust selections, capacity, or candidate and generate a new packet.
- Evidence consists of originals provided by the operator. This command does not run checks or confirm their bound commit, execution environment, signature, or authenticity; omitted evidence is empty. Later review and the existing trusted validation process determine check trustworthiness, whether required materials are complete, and which runs remain missing.
- Collection and input preparation themselves provide no model review, formal candidate approval, or platform approve. Domain expertise can be explicitly invoked through the entry point above, followed by a complete cross-branch advisory report from original runs; source materials and model opinions cannot prove pretraining / post-training semantic acceptance.

Linux supports atomic directory publication; the native Windows implementation ships in the same CLI, with platform boundaries in the [Windows guide](../install/windows.md). This independent entry point does not change Linux / WSL2 constraints on complete formal development execution. Materials include complete project source and check information; share them only through storage and review channels authorized for that project.

Continue: [Prepare and verify exact review material](materials.md) · [Write reports from original evidence](evidence-reports.md).

For a file-grouped view of structured findings, pass the finding rows to `ergora.interfaces.terminal.autopilot_cli.group_review_findings(findings)`. It returns one group per file, ordered by severity within each group, with unlocated findings in `(general)` last. It retains independent leaf and Agent Run IDs even when reviewers flag the same line.
