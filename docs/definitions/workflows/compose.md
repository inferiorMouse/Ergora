# Compose and freeze a workflow

English · [简体中文](../../zh-CN/definitions/workflows/compose.md) · [Documentation](../../README.md)

Workflow packages compose exact versions of specialists or subworkflows into a bounded DAG. A structure-review template can stand alone, or structure, correctness and test-value templates can run in parallel and be chained with an execution template. The structural parent chain determines inheritance; work dependencies pass data only through named ports.

Compile the graph and inspect the selected execution route before running a workflow. For historical Development Tasks, retain the receipts and contracts from the original installation.

Within each dependency level, the compiler orders nodes by ID by default. Set `"ready_order": "declared"` on a workflow to use the order of its `nodes` array within each level. The frozen preview records this order. Dependencies and concurrency limits still determine when each node can start.

The Web console's “Agent and composition library” reuses the same version library, import and preview use cases without requiring project registration. Select an exact workflow version, inspect the static ceilings initialized from its root declaration, and explicitly preview it to see every instance's structural parent chain, predecessor dependencies, named ports, complete resource provenance and assembled prompt; see [page operations](#browse-and-preview-definitions-in-the-page). Static ceilings do not authorize a project, and backend fields are requests. Downloaded definition JSON and preview JSON support reading and comparison; share complete resources and exact dependencies through `export`, `prepare-manifest` below or [freeze the current preview](#freeze-the-current-preview-into-the-persistent-control-directory). [Explicitly revise](revisions.md#revise-workflows-on-the-page) the standard document on the page; see the [workflow guide](revisions.md#view-published-nested-relationships) for the nested canvas and formal handoff.

## Inspect a selected execution route

Use the optional **Inspect specific execution route** field in the definition Console or pass `--admission execution.json` to the existing preview command. The file below selects a standalone graph and supplies the actual root port value and prompt capacity.

```json
{
  "route": "standalone-graph",
  "project": "my-project",
  "inputs": {"task": "Review the original candidate"},
  "max_prompt_bytes": 100000
}
```

```bash
ergora workflow preview structure-review 1.0.0 \
  --grant ./preview-grant.json --admission ./execution.json
```

For `standalone-graph`, use the same port values and limits intended for `ergora workflow run`. Select both `manifest` and `manifest_digest` to check a particular frozen directory against the current preview. Optional `timeout`, `recoverable`, `pause_before_route` and `codex_config` select the corresponding graph options. The graph gate checks known backend configuration and compiles prompts whose leaf inputs are directly forwarded from the root. Producer-dependent and conditionally skipped leaves keep their execution-time admission checks. The report shows the exact static blocker and the requested backend and mode at admitted leaves. Output location, model authentication and live backend readiness belong to the actual execution path.

Graph previews accept `use_project_bindings`, `backend_overrides`, `allow_provider_switch` and `backend_reason` with the same selection rules as graph runs. A blocked CLI preview prints its JSON report and exits with status 1.

To preview the bounded Python fixed-review follow-up, supply `fixed_follow_up` with `branch`, `manifest`, `manifest_digest` and `inputs`. Select the original `pause_before_route` with `recoverable: true`. The preview uses the same local admission checks as `run_graph` and reports the selected branch, manifest digest, grant digest, inputs digest and output projection. Errors tied to a child instance retain the child path. Approval and the live check of the original Job remain part of executing the selected follow-up.



For `single-leaf`, supply `project`, the prepared input `directory`, and its verified `input_digest`. Optional `mode`, `backend`, `model`, `backend_reason` and `codex_config` use the existing `check-input` choices. The preview runs those local admission checks against that exact input.

The response displays required bindings, the selected capability and `runtime_status` separately. A report can show `not_checked` with missing input fields. `not_queried` means the preview did not contact a running service or model. The `composition` object retains the exact previous graph and preview digest. Leaving the selection empty returns the original graph response directly.

Preview and freeze bind the graph and permission grant. Run the supported graph explicitly under the frozen manifest. [Current execution scope](../../architecture/current.md)

## Run a standalone workflow graph

Create an ordinary local project and use a complete manifest plus its digest. Supply a JSON object with exactly the root input port names. A root declaring `task` can use `{"task":"Read the supplied structure and summarize the dependencies."}`.

```bash
ergora workflow run my-project ./complete-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./original-graph-run --max-prompt-bytes 150000 --timeout 300
```

The command schedules read-only, text-only Agent leaves when their declared dependencies are satisfied and the frozen project, root and ancestor concurrency limits allow another call. With a free slot, a successor can start while an unrelated branch is still running. Nested workflows pass data through their declared ports. Each Agent leaf supplies its complete structured reply as `result`, and an all-join maps the outputs of all its declared predecessors by exact instance path.

The graph coordinator records each original Agent attempt and run ID in `run.json` before launch, then checks the current stop, completed calls and result capacity again. An attempt stopped before the Agent runner starts is recorded as `not_dispatched`. One deadline covers the whole graph. By default, a failure fences new dispatch. A global cancellation or timeout also fences dispatch. On a fence, the coordinator waits for the original process owners to collect active calls. Ctrl+C requests cancellation through those owners. On Linux/WSL2, SIGTERM uses the same path.

Read `run.json` in the selected directory for the original manifest, inputs, attempted Agent run IDs and named outputs. Use `ergora run graph leaf` to read each original leaf, including completed leaves from a failed or interrupted graph. The graph retains up to 8 MiB of complete verified leaf results and caps its final output at 8 MiB. Exceeding either limit fails the graph with the original leaf records available. `ergora workflow run` takes an unused directory. A failed, cancelled or timed-out graph returns a nonzero exit code.

To include the advisory Python hotspot report, declare a `tool` node with capability `review.hotspots` and bind its `request` port to a root input. Use the absolute directory and `packet_sha256` returned by `ergora run review prepare`. Pass `--allow-tool review.hotspots` to `workflow run`. The `result` port supplies the same bounded report as `ergora run review hotspots`. The report carries `authority_effect: none`. Use `ergora run graph inspect` to corroborate the original saved report, including when the packet has moved. Tool nodes require the standalone route without `--recoverable`. [ForgeKernel capability](../../agents/forgekernel.md#use-the-generator-in-a-workflow)

### Continue independent work after a declared failure

A standalone Workflow root can include the following declaration when its graph uses only Agents, Workflows and all-joins without a FlowMap gate. In this example the root has a direct Agent named `dependency` and an existing `review` output from an all-join depending on it. The remaining root output `structure` is required.

```json
{
  "completion": {
    "continue_after_failure": ["dependency"],
    "optional_outputs": ["review"]
  }
}
```

For a named Agent, the coordinator can continue after verifying its original normal process exit with a positive code from 1 to 255. It retains the failed attempt and records the code and original run digest in `original_failure`. Hard dependencies on that Agent block their consumers. Independent branches settle under the original deadline. Other failures, including an invalid result or unconfirmed original identity, fence new work. STOP and expiry apply to the entire graph.

If all required outputs are available, the graph returns `succeeded` and publishes each available named output. An optional port blocked by an original failure is omitted from `outputs`, with its producer and the failed instances listed in `unavailable_outputs`. In this example, `structure` is available and the paired `review` is incomplete. If the `review` port is required, the graph returns `failed` and the original structure result remains readable by its Agent run ID. Formal review uses its own candidate-bound responsibilities. [Required and advisory review](contracts.md#static-required-and-advisory-review-declarations)

### Observe an original graph run

After an interrupted run or a lost reply, use the original control home, project, run directory and manifest digest. The command opens the existing control database read-only. SQLite can create or update WAL coordination sidecars during a shared read. The command issues no writes to project records or the graph receipt and does not migrate the database.

```bash
ergora --home ROOT run graph inspect PROJECT DIRECTORY --manifest-digest SHA256
```

The reader verifies the frozen manifest and reports its root, the saved `run.json` status and digest, the recorded output port names and Agent attempts in reservation order. Each attempt includes the reserved input identity and separate observations of the original Agent run, input, prompt and result. For example, a saved `attempted` entry can have an observed `succeeded` Agent run while the graph receipt still reads `incomplete`. For an omitted optional output, the reader checks the producer and the recorded failure against the frozen dependency graph. It reports whether the original attempts corroborate the reason. Use the original Agent run ID for complete result content. [Read an original leaf by ID](leaf-calls.md#read-an-original-composition-run-by-exact-id)

In `route_decisions`, a `corroborated` automatic choice matches the frozen branch list and the original analyzer's verified result. A corroborated supervised choice also checks the original operator action against that recommendation and checkpoint. For `verify-evidence`, the report shows the graph-recorded locator and evidence status with the original native receipt marked `not_queried`. Per-leaf `original_run.process_start` shows the original Agent run's historical direct-child observation. The graph-level `process_start` and `stop_and_cleanup` report `unknown`. Inspection is for observation only. Repeat the read with the same identifiers when more evidence becomes available.

For a recoverable run, `recovery.authorization.state: corroborated` means that the saved authority matches the selected graph, original directory, control home and lock file identity. The `recovery` section also reports the original and current project revisions, clock and stop observations, and any saved terminal status. `recovery.clock.state` reports `invalid` for invalid saved clock data and `unknown` when the current boot comparison is unavailable. Valid saved evidence remains readable when that comparison is unavailable, after expiry or after completion.

`recovery.fixed_check` checks local attempt and completion witness identities and reports the saved `read_cutoff`. Its `recorded_complete` state can accompany captured `attempted` progress if the coordinator advances between the reader's unlocked observations. The original native receipt is `not_queried`, and `recovery.owner_activity` stays `unknown`. `run graph recover` checks admission under the original lock. [Resume an interrupted graph](#resume-an-interrupted-graph)

### Resume an interrupted graph

On Linux/WSL2, select `--recoverable` at the first launch. This mode supports read-only, text-only Agent leaves, nested Workflows, all-joins, typed `choose-agent` routing and the [fixed-check review graph](#resume-a-fixed-check-gated-review). Use the manifest's backend bindings and omit `--codex-config`. The first launch saves the original graph inputs, manifest and same-boot budget, and holds a coordinator lock.

```bash
ergora workflow run PROJECT ./complete-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./original-graph-run --max-prompt-bytes 150000 \
  --timeout 300 --recoverable
```

If the coordinator is interrupted and leaves the run `incomplete`, inspect the original directory first. Continue with the same control home, project, directory and manifest digest. [Graph readback](#observe-an-original-graph-run)

```bash
ergora run graph recover PROJECT ./original-graph-run --manifest-digest MANIFEST_DIGEST
```

Resumption acquires the original coordinator lock and verifies the control home before opening State for writes. It checks the saved project revision, manifest, inputs, remaining budget and original leaf evidence, and corroborates each reservation with its durable pre-send record. It reconstructs the declared outputs of verified successful leaves from their original attempts and Agent run IDs. For a [declared branch failure](#continue-independent-work-after-a-declared-failure), it checks the reserved leaf against the original run, input and prompt, and compares the original failure evidence with the recorded digest if the graph already observed it. Only previously unreserved leaves can start. The original deadline and result limits still apply.

For an automatic `choose-agent` route, recovery derives the selected branch or `none` from the analyzer's verified original result. A [supervised route](#decide-on-a-recommended-follow-up) additionally verifies the original checkpoint and applies its saved operator action. A mismatch blocks resumption. Recovery saves the effective decision before preparing or dispatching the selected branch. A missing decision blocks recovery when dependent work was already prepared or reserved. A conditional branch can start only if selected and previously unreserved. All-joins retain the skipped states of unselected branches. [Conditional routing contract](contracts.md#conditional-agent-routing)

The command refuses an active coordinator, a terminal or explicitly stopped graph, an expired or invalid original clock, or any reserved leaf with unresolved or inconsistent evidence. Keep the original directory and IDs for readback.

### Decide on a recommended follow-up

On Linux/WSL2, add `--pause-before-route root/choose` to the original `ergora workflow run --recoverable` command. Use the exact instance path of one frozen `choose-agent` node. When its analyzer recommends a specialist, the graph holds that route and continues independent work under the original permissions, concurrency and deadline. After runnable work settles, it returns `awaiting_route_decision` with exit status zero. The analyzer's `none` recommendation completes the selector automatically.

Use `run graph inspect` to get `recovery.route_checkpoint.sha256` and the original recommendation. Read the analyzer by its original run ID, then record the decision in the original graph:

```bash
ergora run graph recover PROJECT ./original-graph-run --manifest-digest MANIFEST_SHA256 \
  --route-checkpoint CHECKPOINT_SHA256 --route-action follow-up
```

Choose `follow-up` to use the recommendation or `finish` to skip the conditional specialists. To run a different frozen specialist, use `--route-action select --route-branch root/structure` with an exact path from the checkpoint's `eligible` list. A pinned fixed-review child still requires its original recommendation and `follow-up`. The decision uses the same project, manifest, inputs, permissions and deadline. The original clock keeps running while waiting for the decision.

After a lost reply, inspect the original directory. An `awaiting` checkpoint accepts the same action, branch if selected, and digest while the original graph remains eligible. A `decided` checkpoint carries the saved action and its digest. If the original graph is still resumable, ordinary `run graph recover` recovers that action. A terminal graph remains available through `run graph inspect`.

For a bounded Python follow-up, pass `fixed_follow_up=PinnedFixedReview(branch, manifest, manifest_digest, inputs)` to `ergora.agents.graphs.run_graph` at original admission, with `recoverable=True` and the original `pause_before_route` instance. Select one predeclared branch and an exact fixed-check review manifest with its matching `task` and `check` inputs. The check must already have a passing original receipt. The same supervisor decision selects this child under the original grant, deadline and stop authority. Resume the original parent to recover a corroborated terminal child and its named output. Use `run graph inspect` to read the child receipt, compiled output projection and original Agent attempt. A verified terminal failure retains its status, and an incomplete child remains unresolved.

#### Confirm one packaging consultation

Use `--packaging-consultation` with `--manifest-digest`, `--recoverable`, and `--pause-before-route` for the original route instance. Freeze a custom read-only graph with two direct `reviewer` leaves and a single-branch `choose-agent`. The requester reads root `task` directly. The route reads the requester's original `result`. The recipient depends on the requester and route, with a read scope within the requester's. Supply the original `input_id`, `candidate_id`, `candidate_import`, and `pyproject_excerpt` as strings in root `task`. The recipient receives the approved fixed question and bounded evidence.

Approve the original route checkpoint through `run graph recover`. The graph checks the request against the frozen question and confirms the original input, prompt and result before recording the request and reserving the specialist. The specialist receives the selected fields and stable request ID. The graph confirms the matching original specialist evidence and records its decision before making dependent output available. Read `packaging_consultation` in `run graph inspect` to see the issued request and verified reply decision alongside the original leaf receipts. When a completed graph's reply receipt is missing, inspection reports the consultation as missing and still shows the historical graph and leaf outcomes. The original specialist result is also readable via `run graph leaf`. The original graph deadline and STOP apply to the request, specialist and dependent output.

### Read original fixed verification evidence

For a Workflow graph with a `verify-evidence` node, run the same command with the registered project. Supply the original fixed-verify locator through the declared root input. Use the original verify job's activity scheduling event ID, candidate SHA and receipt SHA256. This input example assumes the graph declares `source`. [registered candidate checks](../../development/run-and-recover.md)

```json
{
  "source": {
    "task_id": "TASK_ID",
    "run_id": "RUN_ID",
    "event_id": 42,
    "candidate_sha": "CANDIDATE_SHA",
    "receipt_sha256": "RECEIPT_SHA256"
  }
}
```

Replace the placeholders and example event ID with values from the original run. The read requires the project's original Linux/WSL2 reference installation, Temporal history and job files. One candidate evidence read can wait alongside dependency-ready Agent calls under the original graph deadline. The coordinator records the verified evidence before making it available on the `result` port. Stop collects the original reader before the graph returns. The graph receipt records each original locator and the read outcome in `verification_reads`. Formal verification, approval and candidate release continue through their original owners. [Node and port contract](contracts.md#original-fixed-verification-evidence)

### Gate an advisory review on a completed fixed check

On Linux/WSL2, create a read-only child workflow with one `reviewer` leaf named `review` reading the root `task` directly. Export `result` through an all-join of that leaf. Import the child and insert the exact ID, version and digest from its receipt in this root fragment, together with the root's own identity, description, resources, read-only permissions and limits.

```json
{
  "schema_version": 1,
  "inputs": ["task", "check"],
  "outputs": {
    "proof": {"node": "verify", "output": "result"},
    "result": {"node": "correctness", "output": "result"}
  },
  "nodes": [
    {"id": "verify", "operation": "verify-fixed-check", "depends_on": [],
     "inputs": {"source": {"input": "check"}}},
    {"id": "correctness", "ref": {
       "kind": "workflow", "id": "CHILD_WORKFLOW_ID", "version": "CHILD_VERSION",
       "digest": "CHILD_DIGEST"
     }, "depends_on": ["verify"], "inputs": {"task": {"input": "task"}}}
  ]
}
```

Authorize the fixed check with this gated manifest's exact path and digest, the leaf `root/correctness/review` and the local review packet for the exported candidate. Use `ergora run candidate-check authorize` and the registered executor to run it separately. Prepare the graph task from the same packet and manifest, then read the original check status by operation ID. [registered candidate checks](../../development/run-and-recover.md)

```bash
ergora run review prepare-graph-task ./review-packet --source-sha256 PACKET_SHA256 \
  --manifest ./gated-review-manifest --manifest-digest MANIFEST_DIGEST > ./review-task.json
ergora run candidate-check status PROJECT OPERATION_ID > ./fixed-check-status.json
```

Create `graph-inputs.json` with exactly two fields. Copy the returned `task` object unchanged into `task`. In `check`, copy the original `operation_id`, `request_file_sha256`, `job_sha256` and `candidate_sha` from the check status. For an already completed check, require `succeeded`, `cleanup_confirmed: true` and `stop_requested: false`. Add its exact `receipt_sha256` and `fixed_results_sha256`.

For an already authorized check in `queued` or `attempted` state, use the waiting form of the same `check` object. It takes an integer `wait_seconds` from 1 to 3600 in place of the two terminal digests.

```json
{
  "operation_id": "OPERATION_ID",
  "request_file_sha256": "REQUEST_FILE_SHA256",
  "job_sha256": "JOB_SHA256",
  "candidate_sha": "CANDIDATE_SHA",
  "wait_seconds": 120
}
```

The registered executor watcher runs the original Job. The gate observes it until the earlier of the original graph deadline and the requested wait window. The Job retains its original authorization, attempt and clock. To stop that Job, explicitly use `task candidate-check-stop` with its original operation ID, Job digest and `--confirm`.

```bash
ergora workflow run PROJECT ./gated-review-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./gated-review-run --max-prompt-bytes 1000000 --timeout 300
```

The gate validates the original terminal proof against the exact candidate, receipt, authorized project revision, manifest, leaf and task reconstructed from the saved packet. Timeout, stop, unknown outcomes and missing or mismatched evidence block the reviewer. The graph's `proof` output records the verified receipt and fixed-results digests along with the review-input identities. The separate `result` output carries the single advisory review of the unchanged task. Inspect its saved Agent evidence with `ergora run graph leaf`. Check launch and recovery authority stay with the original check owner. [Observe the graph readback](#observe-an-original-graph-run)

#### Resume a fixed-check-gated review

Use the exact gated manifest above and launch with `--recoverable`. Supply either the completed `check` object with both terminal digests or the wait locator for an already authorized Job. If the coordinator is lost, resume in the same control home and run directory under the conditions below.

```bash
ergora run graph recover PROJECT ./gated-review-run --manifest-digest MANIFEST_DIGEST
```

When passing proof is saved, recovery rechecks it through the original native reader under the cutoff recorded for the first gate observation and the original graph deadline. It verifies the original Job, receipt, report, confirmed cleanup and their binding to the authorized project revision, candidate, packet, manifest and reviewer task. The unreserved reviewer can then start under the remaining original graph budget. A previously reserved reviewer requires its verified successful original result.

If that proof came from a wait, recovery uses a completed lookup of the same Job, pinned to the receipt and report digests captured in the proof. The graph keeps the original wait locator and the saved `proof` value.

A native proof reader can outlive the coordinator and keep the original graph lock. Resume can be refused until that reader exits, and the original cutoff still applies. If graph progress still says `attempted`, recovery can reconcile it from a matching durable completion witness only when no prepared dependent input or reservation exists.

An unfinished wait can continue once `run graph recover` acquires the original lock. The original durable wait attempt must match the saved `attempted` progress, and the directory must have no completion record, prepared dependent input or reservation. Resume observes the same authorized Job read-only under the first observation cutoff and the original graph deadline. It durably records passing proof before preparing the reviewer. A missing or mismatched attempt, partial or mismatched proof, stop or expired cutoff blocks resumption.

The original executor retains the fixed-check Job's execution, stop and cleanup authority. Formal `verify-evidence` uses ordinary standalone execution. [Observe the original graph](#observe-an-original-graph-run)

### Choose a follow-up Agent

Use the fragment in a `workflow.json` (`schema_version: 1`) with ID `conditional-review` and version `1.0.0`. Keep the usual root description, resources, read-only permissions and limits. Replace each example `ref` with an imported Agent's exact ID, version and bundle digest. Give the analyzer instructions for choosing `structure`, `dependency` or `none` in `artifacts.route`. Both reviewers take the root task as input. [Agent definitions](../agents.md#create-and-modify-definitions) · [Routing contract](contracts.md#conditional-agent-routing)

```json
{
  "schema_version": 1,
  "inputs": ["task"],
  "outputs": {"findings": {"node": "gather", "output": "result"}},
  "nodes": [
    {
      "id": "analyze", "depends_on": [],
      "ref": {"kind": "agent", "id": "route-analyzer", "version": "1.0.0", "digest": "ANALYZER_DIGEST"},
      "role": "inspector", "permissions": {"read": ["definitions"], "write": [], "shell": false, "network": []},
      "inputs": {"task": {"input": "task"}}
    },
    {
      "id": "select", "operation": "choose-agent", "depends_on": ["analyze"],
      "inputs": {"source": {"node": "analyze", "output": "result"}},
      "branches": ["structure", "dependency"]
    },
    {
      "id": "structure", "depends_on": ["select"],
      "ref": {"kind": "agent", "id": "structure-reviewer", "version": "1.0.0", "digest": "STRUCTURE_DIGEST"},
      "role": "reviewer", "review_requirement": "required",
      "permissions": {"read": ["definitions"], "write": [], "shell": false, "network": []},
      "inputs": {"task": {"input": "task"}}
    },
    {
      "id": "dependency", "depends_on": ["select"],
      "ref": {"kind": "agent", "id": "dependency-reviewer", "version": "1.0.0", "digest": "DEPENDENCY_DIGEST"},
      "role": "reviewer", "review_requirement": "required",
      "permissions": {"read": ["definitions"], "write": [], "shell": false, "network": []},
      "inputs": {"task": {"input": "task"}}
    },
    {"id": "gather", "join": "all", "depends_on": ["structure", "dependency"]}
  ]
}
```

With a preview grant in `./preview-grant.json`, import and preview the exact definition, then freeze the complete manifest. Use the `digest` returned by `verify-manifest` as `MANIFEST_DIGEST`. Put the task text under `"task"` in `./graph-inputs.json`.

```bash
ergora workflow import ./conditional-review
ergora workflow preview conditional-review 1.0.0 --grant ./preview-grant.json
ergora workflow prepare-manifest conditional-review 1.0.0 --grant ./preview-grant.json --directory ./conditional-review-manifest
ergora workflow verify-manifest ./conditional-review-manifest
ergora workflow run my-project ./conditional-review-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./conditional-review-run --max-prompt-bytes 150000 --timeout 300
```

Read `route_decisions` and the joined `findings` in the original `run.json`. A `none` decision marks both branches skipped. Use the standalone graph route for this operation. [Routing and evidence contract](contracts.md#conditional-agent-routing)

## Use bundled domain compositions

Run `ergora workflow presets` to retrieve the exact roots and versions in your installation. `install-preset` imports full packages in dependency order. Repeating an identical import preserves its identity. Save the installation receipt's `root.id`, `root.version`, and `root.digest`.

| Preset | Current workflow root | Purpose |
|---|---|---|
| `training-optimization` | `ergora-training-specialist-proposal@1.0.14` | Runtime probe, four parallel domain specialists, synthesis, and independent measurement review across nineteen canonical directions. [Direction selection](../../training/specialists.md) |
| `engineering-review` | `ergora-orthogonal-review@1.0.14` | Four required reviews of the same candidate covering architecture, code quality, correctness, and test quality. [Invoke and aggregate](../../review/invoke-and-aggregate.md) |
| `training-flow-map` | `ergora-training-flow-map@1.1.8` | Map complete training source and configuration through `root/map`. [Getting Started](../../getting-started.md) |
| `evidence-report` | `ergora-evidence-report@1.0.7` | Author engineering, research, or experiment reports from original materials through `root/author`. [Evidence reports](../../review/evidence-reports.md) |
| `optimization-report` | `ergora-optimization-report@1.0.6` | Report original baselines, candidates, measurements, and decisions through `root/author`. [Optimization reports](../../review/evidence-reports.md) |
| `template-forge` | `ergora-template-forge@2.0.4` | Closed-loop Stage-2 template authoring, validation, and empirical adversarial stress-testing. [Template authoring](../../delivery/bundled-presets.md) |
| `training-optimization-loop` | `ergora-training-optimization-loop@1.0.8` | Each training round runs a read-only planner, a workspace executor and an independent measurement reviewer. [Bundled presets](../../delivery/bundled-presets.md) |
| `dev-loop` | `ergora-dev-loop@1.0.7` | Closed-loop Stage-2 planning, autonomous workspace implementation, and skill-composable troubleshooting (attach `ergora-root-cause-diagnosis` via `--leaf-skill`) with host-evidence-bound independent review. [Bundled presets](../../delivery/bundled-presets.md) |

```bash
ergora workflow presets
ergora workflow install-preset engineering-review
ergora workflow show ergora-orthogonal-review 1.0.14 --material
ergora workflow agents show ergora-architecture-reviewer 1.0.7 --material
```

Preview and freeze the selected root using the [complete-manifest procedure](#save-and-share-a-complete-composition), or use `workflow lock --preset` and `workflow sync` to share the exact dependency closure. Both report authors consume the same Skill from the shared library. Each frozen bundle includes the complete resources and digests. Attach pretraining and posttraining Skills to [custom domain reviewers](../../review/training.md) when needed.

List the installable workflow definitions with `ergora workflow presets`.

## Run the example

Install basic Ergora first using the [installation guide](../../install/linux.md); these commands require no model credentials, Web, issue or Temporal service. Example files are in the repository's [examples/composition](../../../examples/composition/README.md). From the repository root, import dependencies before the workflows that reference them:

```bash
ergora workflow agents import examples/agents/kernel-implementer
ergora workflow agents import examples/agents/architecture-reviewer
ergora workflow agents import examples/composition/agents/correctness-reviewer
ergora workflow agents import examples/composition/agents/test-value-reviewer
ergora workflow check examples/composition/parallel-review --material
ergora workflow import examples/composition/structure-review
ergora workflow import examples/composition/correctness-review
ergora workflow import examples/composition/test-value-review
ergora workflow import examples/composition/parallel-review
ergora workflow import examples/composition/kernel-delivery
ergora workflow list
ergora workflow show kernel-delivery 1.0.0 --material
ergora workflow preview kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json
ergora workflow export kernel-delivery 1.0.0 ./shared-kernel-delivery
```

`check` validates one package's schema, resources, paths and local graph without resolving library dependencies or creating State. `import` also resolves the entire dependency tree and checks ports, inheritance, permissions and this definition's budgets; missing references or digest drift fail. `preview` additionally applies explicitly supplied project authorization ceilings, reading the library without creating or migrating State. `show` displays this package's materials; leaf `resources` and `prompt` in the preview contain the complete static materials from the entire ancestor chain.

The example expands to 10 instances: a root, an implementation Agent, an overall review workflow, three review subworkflows, three reviewer Agents and an all-join. `root/implement` precedes `root/review`; the three ready branches inside the overall review can run in parallel, and `root/review/gather` waits for all three. Repeated references to the same subworkflow create instances with distinct paths.

The example Agents use Codex and Claude Code. Preview shows only the requested backend, without checking installation or authentication or promising model quality or independent errors. To change a backend persistently, create a new Agent version and update references along the chain; single-leaf calls also support an explicitly recorded per-call override. See [Agent entry points](../../agents/backends.md) for project-role calls.

## Save and share a complete composition

After importing the examples, save the root workflow together with every recursive dependency:

```bash
ergora workflow prepare-manifest kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json --directory ./kernel-delivery-manifest
ergora workflow verify-manifest ./kernel-delivery-manifest
ergora workflow verify-manifest ./kernel-delivery-manifest --material
```

Share the entire output directory. A recipient with basic Ergora installed can run `verify-manifest` without first importing the same definitions, creating a project or starting services. The bundle's `manifest.json` records the exact root version, supplied grant and complete graph digest; `composition.json` preserves all stable instances, named ports, dependency/join relationships, ancestor resource provenance, complete static prompts, permissions and budgets; `assets/` carries every exactly referenced definition, Skill directory and context. Repeated references copy a definition once, while instance state remains distinct by path.

Verification rebuilds the complete graph from bundled resources and checks identity byte for byte, refusing missing, modified or extra files and unreferenced definitions; it does not depend on the original library location or current backend catalog. New preparation still checks current definition admission and does not overwrite an existing directory. It shares complete asset/capacity checks and atomic publication with single-leaf inputs, explicitly refusing complete bundles exceeding 10 MB or 500 files.

To use a leaf, prepare a UTF-8 task file and generate its input directly from the complete bundle:

```bash
ergora workflow prepare-from-manifest ./kernel-delivery-manifest root/review/structure/review --task ./review-task.txt --directory ./prepared-review --max-prompt-bytes 30000
```

This rechecks current definition admission and the entire graph identity; a verifiable old bundle is not necessarily callable today. Use the generated input through [explicit check-input/run-input](leaf-calls.md#call-a-prepared-leaf). It neither executes graph predecessors or ports nor creates State or depends on the recipient's original definition library.

The static manifest records `execution_authorized: false`. Subsequent admission checks the task, its binding and the selected operation.

### Freeze the current preview into the persistent control directory

In the page's “Agent and composition library”, preview the exact workflow and explicit ceilings, then click “Save current preview as complete manifest”. This saves the currently selected root, excluding editor buffers and the comparison target. Success returns the complete bundle's absolute path, `digest` and original `preview_sha256`; Development Task definitions use this `path` and `digest`. The page's “Download composition-preview.json” remains a reading aid and cannot replace the complete directory.

The CLI uses the same use case and requires explicitly submitting the reviewed preview digest:

```bash
ergora workflow preview kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json
# Insert the actual preview_sha256 returned above; do not create a task with the example placeholder.
ergora workflow freeze-manifest kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json --preview-sha256 PREVIEW_SHA256
ergora workflow show-manifest PREVIEW_SHA256 --material
```

The complete bundle lives at `composition-manifests/PREVIEW_SHA256/` under the current control directory, following `--home`/`ERGORA_HOME` and the platform's default persistent directory; a complete control-directory backup includes it. The first save reruns original admission and checks the preview digest; changes to ceilings or definition identity require another review. Retrying the same digest verifies the original complete bundle without overwriting an existing directory; file/definition/material identity that fails complete verification is explicitly refused. Empty directories are copied and retained but excluded from the digest under the existing contract; stable additions/removals of empty directories do not change identity.

If the save response is lost, retain the original digest and query “Read saved bundle by current digest” or `show-manifest`; after a refresh, preview the same exact version and ceilings again before reading. Reading requires neither the source library nor a currently available backend; independently use `show-manifest` or `verify-manifest`, without equating historical readability with current executability. HTTP uses `POST /api/composition/manifests` (the original preview request plus `preview_sha256`) and `GET /api/composition/manifests/PREVIEW_SHA256?material=true`; writes still require local same-origin access and the original request headers. Saving creates no project, task, approval or Agent call.

## Nested workflow definitions

Use `ergora workflow` to inspect, import, share and preview versioned Agent and subworkflow DAGs. A leaf preview lists ancestor materials, permission chains, named ports and global budgets. Follow the [worked example](#run-the-example) for the command sequence. Formal execution retains the original six-stage approval contract.

### Browse and preview definitions in the page

Start `ergora ui web` and open “Agent and composition library” without first registering a project. These libraries belong to the current persistent control directory; switching projects does not change them.

1. Explicitly import a desired composition under “Built-in domain compositions”. Reimporting the same version retains the same identity. Governance, large development and training proposals can be imported independently.
2. Select an exact version in the Agent/subworkflow list. Details display the standard definition, complete own resources, package-file identities and default-backend request. Share complete Skill-attachment packages with CLI `export`; the page's downloaded “Definition JSON” contains only the definition body and cannot replace a complete package.
3. After selecting a workflow, inspect “Static preview limits JSON”, then “Preview complete composition”. Initial values come from the root definition; edits affect this static validation only and grant no project permissions. Errors appear on the page while edited text remains available.
4. Select an instance in the published nested graph, or use the instance-table buttons by keyboard, to inspect complete ancestor resources, sources, permissions, ports, budgets and assembly hints. Nested boxes, dashed dependencies and blue named data represent three relationships. Full paths distinguish repeated references. “Open selected exact definition” and “Open structural parent definition” return to the corresponding editor. Download exact preview JSON for inspection/comparison.
5. After review, “Save current preview as complete manifest” saves this root and every definition/Skill attachment to persistent control storage. Returned `path` and `digest` can be formal-task definition inputs. Saving creates or starts no task. On a lost reply, first “Read saved package by current digest”. If the source library is unavailable, independently verify with `ergora workflow show-manifest PREVIEW_SHA256`; see the [complete steps](#freeze-the-current-preview-into-the-persistent-control-directory).

Inspect the nested paths and their inherited resources in the expanded preview.

Use [CLI resource revisions](../resources.md#revise-complete-resource-files) to modify instructions/context, complete Skill directories and ordinary attachments: pin the original package, preview complete differences and suggested digest, explicitly accept that same candidate, then check/publish a version. Both definition kinds share this contract. Binary files, executable bits and empty directories remain explicit; historical files support byte-window reads. The page's “Resource and attachment editing” can also read/upload complete files, stage operations, preview differences and explicitly accept the digest before check/publish; see the [page resource steps](../resources.md#edit-resources-and-attachments-in-the-console). Bodies, operations and accepted identity enter history together. Unapplied bytes remain separate; a downloaded editing buffer excludes unedited original package content.

When changing nested compositions, follow the [dependency-chain steps](revisions.md#publish-resource-revisions-through-the-complete-dependency-chain): publish specialists/subworkflows before the new root. Prepare new input from that root; old snapshots retain old materials. To establish that attachments actually reached the model, check this invocation's original list/read evidence through [complete-read verification](leaf-calls.md#verify-complete-attachment-reads).

## Import domain-specialist compositions

Use the saved manifest digest to bind later leaf or graph preparation to this preview.

For parent/child permission changes, follow [joint revisions](revisions.md#jointly-revise-parent-and-child-permissions), publishing versions from inner definitions to root, then provide an explicit grant and check actual invocation capabilities. Parallel instances of the same specialist need distinct node IDs and a complete all-join. Different review responsibilities require a new subtemplate version; see [repeated instances and backend selection](revisions.md#repeated-instances-responsibilities-and-backend-selection).

### Import a complete workflow directory in the page

In “Agent and composition library”, select “Import workflow directory”. Enter the directory on the console machine containing `workflow.json` and all own resources; a retrospective export directory from the next section is suitable. Check the displayed control directory and explicitly submit. The library is shared in this control directory without depending on the current project. The receipt contains original ID/version/digest, definition and resource-file identities. Retain it, close the window, “Refresh definition library” on this page, then select the receipt's exact version. The global “Refresh” at the top does not reread the definition list.

Identical content/version retains the same identity. Different content at the same version is refused; select a new version. Import publishes only this root package, so import Agent/subworkflow dependencies beforehand. Original import/preview checks complete references, ancestor resources and permissions. After selecting a new version, preview under the original limits above and explicitly save a new manifest. To roll back, select the original version/manifest again; old tasks retain original materials. Import does not automatically select a new version, preview, save or execute.

An abnormal request may have executed. First refresh the library and select original ID/version to check its digest, or read its original package with `ergora workflow show WORKFLOW_ID VERSION --material`. Do not delete original records to force retries. After closing the window or leaving its source page, late replies do not manipulate subsequent windows. Reopening requires checking original records again. The HTTP equivalent is `POST /api/workflow-definitions/import` with `{"directory":"/path/to/workflow-bundle"}`, retaining same-origin protection and `X-Ergora-Request: 1`.

Continue: [Workflow data and execution contracts](contracts.md) · [Inherited resources, permissions and static budgets](permissions.md) · [Invoke and inspect one frozen workflow leaf](leaf-calls.md).
