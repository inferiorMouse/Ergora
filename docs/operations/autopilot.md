# Config-Driven Autopilot and Template Supervisor

English · [简体中文](../zh-CN/operations/autopilot.md) · [Documentation](../README.md)

Use `ergora run start CONFIG` to freeze a workflow and start execution. Add `--no-advance` to inspect it first. Read `ergora run status RUN_ID` before using `ergora run advance RUN_ID` to continue. A pause requests a checkpoint. STOP requests cancellation. For an uncertain submission, keep the operation ID and follow [detached Job recovery](#detached-jobs-and-recovery) before sending more work.

## 1. Quick start

Run `ergora run init --out autopilot.yaml` and edit the project and goal. The default `training-optimization-loop` uses one workspace executor and an independent reviewer for milestones and delivery. Set `WORKTREE` to the absolute path of a clean Git worktree. Passing `--workspace-dir` authorizes the executor to edit files and run commands there.

```yaml
project: demo-opt
workflow: training-optimization-loop
goal: Reduce training step time while preserving numerical results
```

```bash
ergora run start autopilot.yaml --workspace-dir "$WORKTREE"
```

Both optimization presets include `ergora-training-flow-map` for the executor to trace uncertain execution order and resource lifetimes.

Inspect the installed preset and its [backend requirements](../agents/backends.md) before dispatch. A protected provider switch needs `allow_provider_switch: true` and a `backend_reason` in the routing override.

Save a reusable profile for read-only reporting. Supply the task and original material before dispatch. Linux owner receipts require a supported read-only workflow and manual final acceptance.

```bash
ergora run init --workflow evidence-report --out report.yaml
```

Set the project and goal in `report.yaml`.

```bash
ergora run profile save opt-train ./report.yaml
ergora run start --profile opt-train --leaf-skill root/author=ergora-optimization-report --no-advance
```

Use a trusted local control home. New dispatch and reservation recovery require the original Linux boot and monotonic clock domain. You can still inspect the original run and issue STOP after a clock change.

To attach an external operator-selected read-only UTF-8 evidence file at start time (for example, freezing inputs and inspecting admission with `--no-advance` before running leaves):

```bash
ergora run start --profile opt-train --evidence-file ./baseline.json --no-advance
```

Use `--evidence-file` once per local UTF-8 evidence file. Autopilot rejects NUL bytes and symlinks, including symlinked parent directories. It freezes the original bytes, size and SHA-256. Admission displays the portable filename, size and digest. If any Agent leaf inlines evidence, each file must fit 64 KiB and the combined inline context must fit 256 KiB. When every Agent leaf uses Task MCP, it receives an index of up to 32 attachments of at most 64 KiB each. Larger files span ordered UTF-8 parts. The original evidence, packet entries, context files and source excerpts together must fit the 32-input limit. Use repository-relative paths for `inputs.context_files` and use `ergora run handoff attach-evidence` for post-execution evidence.

Use full command names such as `ergora run profile list` in scripts. The CLI also resolves unique command prefixes.

### Frozen resources for each leaf

Autopilot freezes one rendering policy and one projection policy at admission. Each leaf receives the shared prefix and its own instructions. Resume requires the frozen dependency edges, backend bindings and timeout policies. A handoff requires the recorded reviewer requirements and provenance. If a run lacks these records, keep its original evidence and start a new run.

A graph can share one digest-addressed copy of each frozen attachment across its leaves. A leaf's input identifies its permitted Skill attachments and operator evidence by URI, size, SHA-256 and provenance. Task MCP lists those URIs and serves bounded reads with `next_offset`. Keep the original inventory with the run for recovery. Standalone exports carry their own resources, as do the leaf-local inputs required by Antigravity's Landlock sandbox.

For `engineering-review`, attach a bundled domain Skill to the correctness reviewer at admission.

```bash
ergora run start review.json --leaf-skill root/correctness=ergora-pretraining-reviewer
```

Run `ergora workflow presets --skills` or `ergora project skill list PROJECT` to see the available shared Skill IDs.

In a config or saved profile, use `"leaf_skills": {"root/correctness": "ergora-pretraining-reviewer"}`. Each full Agent leaf path accepts one selector or a list. Repeating the flag adds to the configured selection. Each leaf loads its distinct selectors in sorted order.

The run freezes each complete tree once. Its admission record lists the Skill ID, tree digest and run-relative path for each selected leaf. Only that leaf receives the instructions and attachment handles under its read grant. The host must provide access to supporting files. Task MCP records the byte ranges delivered and enforces complete reads only for files named in an explicit `exhaustive_ingestion` contract. Supporting files listed under YAML frontmatter `optional_references: [references/...]` in `SKILL.md` are excluded from prompt inlining and `text-only` blockers, and are exposed on demand in Task MCP (`optional_reference=true`) with intact native delivery verified on any card actually read. Admission checks the complete prompt against the leaf’s byte limit. Advance and retry verify the frozen trees before dispatch. Standalone exports include the complete workflow for independent verification. The backend receives the selected prompt and, in Task MCP mode, its permitted URIs.

### Attach a personal knowledge base

Keep private framework or infrastructure notes in a Skill directory outside the repository. No commit is needed. Match the directory name to the `name` in `SKILL.md`. Use 1–64 lowercase letters or digits with single hyphens between words. The `ergora-` prefix is reserved.

```bash
ergora project skill import demo-opt ../local-guide
```

The first import activates the baseline. Later candidates replace the head only on adoption. The default `activation: index` adds a one-line description to Task MCP leaves, up to 12 entries and 4096 bytes per leaf. The body and every attachment are optional reads. Unread entries stay out of Skill exposure records. Text-only leaves report skipped entries. Only verified reads that delivered bytes count, including reads before a failure or retry. The 10 MB manifest limit covers the definitions, compiled materials and each distinct Skill tree. If automatic selection would exceed it, admission reports `project_skill_budget_capped` and skips the excess.

Use frontmatter such as `applies_to: {workflows: [engineering-review], roles: [reviewer], leaves: [root/correctness]}`. Any value within a dimension can match and every specified dimension must match. Reviewer-only workflows require an explicit scope for automatic selection. Blind proposers are excluded. Use `activation: eager` to attach instructions within the automatic prompt budget. It requires a scope. Use `activation: manual` for explicit bindings only.

Pause automatic selection with `ergora project skill deactivate demo-opt local-guide` and resume with `activate`. Both commands accept `--expected-revision` from the current head and reject stale changes. Use `--no-project-skills` for one run or `project_skills: false` in a profile. Use `--project-skills` to enable automatic selection for one run. Explicit bindings still apply.

Set `DIGEST` to the full `digest` from the import (64 lowercase hex digits) before starting `engineering-review` in the same project.

```bash
ergora run start review.json --leaf-skill "root/correctness=project:local-guide@${DIGEST}"
```

For a config or profile, replace `<sha256>` with that digest.

```yaml
leaf_skills:
  root/correctness: ["project:local-guide@<sha256>"]
```

Use one version per name across the run. Blind proposers reject extra Skills. Admission records the selector and source. Resume reads only the frozen manifest, even after a head change or local deletion. The selected backend can read this material. Protect the run directory and exports accordingly.

### Run a Job benchmark

Use an installed workflow with exactly three leaves. Bind the Job request to a root input. The read-only `experiment-planner` depends on the Job. A distinct required read-only `reviewer` depends on both. Pin both Agent references and use the granted Job capability. You can choose the leaf and input names.

Set `loop.feedback_node` to the reviewer's full path. For example, a workflow with `root/sample`, `root/select` and `root/assess` can bind the Job request to `driver` and use `root/assess` for feedback. Specify the metric, comparison and target. In `loop.benchmark`, freeze the job request, seed, allowed candidate digests, baseline, workload, quality oracle, constraints and unit. A local request pins the driver's SHA-256. Strict local scoring also requires `executable_sha256` for the executable. A Kubernetes request pins the image digest and sets zero retries. At start, pass the matching `--allow-tool job.local` or `--allow-tool job.k8s`.

For each measured round, the checkpoint reads the original successful job output and recomputes the mean of the candidate column in the paired samples. It checks the independent review, quality result, scoring window and drift from the seed baseline before advancing the incumbent on a strict improvement. Baseline drift tolerance defaults to zero. In strict black-box scoring, a challenger also needs official evidence for 8–128 valid, unprofiled interleaved pairs against the frozen comparator. The lower bound of the paired 95% bootstrap interval must strictly exceed the frozen improvement threshold. A grant that requests parity also requires independent parity evidence.

Two consecutive gains below 1% with a target gap above 10%, or two consecutive out-of-memory trials hitting the same wall, flag a stall. An explicitly granted diagnostic can use the next ordinary round with a 180–300 second timeout, subject to the remaining budget. A verified diagnostic bound must cover every admitted candidate under the frozen constraints. When the design and independent review corroborate that bound, status and the accepted handoff carry `loop_stop_reason` set to `ceiling_reached` and a `decision_card` with the incumbent, physical bottleneck and possible constraint relaxations.

## Frozen files and repository inspection

If a read-only leaf will inspect a baseline or candidate from `--workspace-dir`, use the registered checkout or a linked worktree. A standalone clone can share the same commit and still fail admission. An explicit `inputs.repo_view` selects the registered repository for the initial view. Downstream reviewers still need the workspace candidate.

To enable the ledger in a custom workflow, declare `"trial_roles":{"writer":"root/execute","reviewer":"root/review"}` in the root `workflow.json`. The sole writer needs workspace writes and shell access, with optional Task MCP `web_search`. A separate required read-only reviewer must depend on it. An optional upstream `planner` needs read access to the workspace and ledger. Execution still requires a workspace grant.

In `training-optimization-fork`, `root/calibrate` owns the trial budget and measurement requests. `root/review` independently reviews the captured candidate. The text-only `root/propose` receives the problem brief without workspace access, experiment history or shared cases. Blind leaves cannot hold trial roles. At final acceptance, `decide RUN_ID revise` preserves the proposal and restarts calibration.

In `training-optimization-loop`, an explicit initial view must match the workspace baseline. The executor receives the incumbent and prior measurements in its ledger. A reviewer can request another round while retaining a verified gain below target. A rejected commit remains available at `refs/ergora/abandoned/<run_id>/r<n>`. If the worktree is dirty or its branch or commit changed unexpectedly, the run pauses for reconciliation. Check `working_incumbent_head` before closing a run.

Read the header of `workspace/ws-*.md` before evaluating a result. The section index gives one-based line ranges for focused reads. It flags clipped diffs and logs, read failures and collection limits. When collection stops at a limit, the number of additional omitted files is unknown.

The sealed workspace receipt records both sides of each rename in `diff_paths` and the full names of captured files in `evidence_paths`. Scope checks use these paths even when a patch is clipped or a file is available only in the evidence directory. Text inside a patch or log cannot declare additional paths.

Autopilot reserves inline space for task text, the task file, source excerpts and any prompt-inlined evidence. It then visits `inputs.context_files` in order. A file stays inline if its full raw size is at most 65,536 bytes and the inline total fits 262,144 bytes. Each context file must be NUL-free UTF-8 and at most 8 MiB. Files that exceed either inline limit are stored whole in the run’s artifact directory. Leaves whose inherited read grants cover the workspace path receive a virtual URI and digest and can page or query the original bytes after the source is removed. An implicit mode can resolve to `task-mcp`. An explicit incompatible mode or backend blocks admission for the affected leaf.

To inspect committed source, set `inputs.repo_view.commit` to the full Git commit OID and optionally list relative paths in `inputs.repo_view.paths`. A Task MCP leaf needs an inherited `workspace` read grant. Admission records the commit and effective mode. The host materializes ordinary Git blobs once and the leaf can list, read and search the frozen tree. Dirty working-tree edits are outside that view. An admitted `review.hotspots` node can use the verified `--review-packet DIR` directly. Command Jobs still require the selected request, shell permission and `--allow-tool`.

Read-only work and privately staged exploration use the existing round and wall grants. A command tool with declared writes, network access or a shared export shows its selected action before dispatch. Approve it with the displayed `--decision-id`. Wall exhaustion permits abort only. A loop that exhausts its rounds pauses for a final decision. Repeated stalls remain visible in the benchmark record and do not end the loop. Further execution needs a fresh grant. Explicit human gates, independent review and owner-backed manual acceptance still apply.

## Detached Jobs and recovery

For an Autopilot tool node, set `detached` to `true` in the selected Job request. Grant the matching `--allow-tool job.local` or `--allow-tool job.k8s` and approve any external action card. Omitting the option keeps the caller waiting for completion. The host runs `job_submit` with the frozen request. After submission the driver returns with status `waiting_external` (WAITING_EXTERNAL). The model and dispatch worker can exit. A local GPU Job keeps its own guard owner until cleanup.

Run `ergora run advance RUN_ID` to observe the original Job. An active Job leaves the run waiting. Success feeds the original verified output to the next node. Failure, cancellation or timeout settles the attempt under its existing budget. Use `ergora run stop RUN_ID` to request cancellation. Check the resulting status for confirmation.

If an acknowledgement was lost, Autopilot tries up to three lookups by operation key. An unavailable or inconclusive lookup leaves the operation in `unknown_resolution_required` and the run in `needs_reconciliation`. Find the operation ID in the stop reason. Check the original provider, then choose one command.

```bash
ergora run resolve OP_ID --attach HANDLE --note "Verified original Job UID"
ergora run resolve OP_ID --confirm-absent --note "Verified no Job was created" --json
ergora run resolve OP_ID --abandon --note "End the run"
ergora run resolve OP_ID --complete --note "External training job finished"
```

- Attach the original UID or a quoted JSON `JobHandle` with the original attempt and provider scope. Supply the full handle for a nondefault Kubernetes controller label.
- Confirm absence only after establishing that no Job was created. Advancing then retries with a fresh key, subject to approval and the remaining budget.
- Abandon ends the run. On the next advance, Autopilot requests cancellation of an attached provider-owned Job and waits for confirmed cleanup. If no handle is available—or for an agent-reported `external_wait`—external cleanup remains operator-managed; check the provider manually.
- Complete applies only to a workspace executor's `external_wait` handoff (`waiting_external`). When an executor yields on a queued external job, Autopilot pins the paused workspace commit, carries pre-pause evidence drops forward, and pauses without charging wait wall time. Once the external job finishes, run `ergora run resolve OP_ID --complete [--note ...]` and then `ergora run advance RUN_ID` to resume the executor with the bound external-operation diagnostic and verified paused commit. Spent active time and shots stay charged. The writer can read the continuation and operator resolutions in `continuation/resume.json`. Oversized notes carry a digest for verification.

Provide a nonempty, single-line `external_wait.summary` of up to 2,000 characters. Put multiline continuation details in `resume_hint`.

Each decision records an `external_operation_resolved` event. Run `advance` again to apply the outcome to the graph. Use `run` or `ru` for run commands since `r` now matches both `run` and `resolve`.

## Optimization trials

The bundled executor defaults to `high`. To enable persistent reasoning only on the executor, set its route in your run config.

```yaml
routing:
  node_overrides:
    root/execute:
      backend: codex
      model: gpt-6.3-astra
      effort: persistent
```

The reviewer keeps its own effort. Inspect `admission.routes` for requested and effective values. A persistent leaf may stay silent until its booked deadline unless you set `inactivity_timeout_seconds`. STOP and the original hard deadline still apply. The writer budget reserves time for downstream review, host verification, capture and cleanup within the remaining wall grant.

For non-trial writers, let `R` be the remaining wall time and `H` the available leaf grant in seconds. Capture and cleanup reserve `min(120, 0.10 × H)`. Downstream verification reserves `min(480, 0.35 × R)` for required development or troubleshooting reviews and `min(600, 0.40 × R)` for Template Forge host checks. It reserves zero when neither obligation remains. The writer gets `max(0, min(H - capture, R - downstream - capture))`, including any inline acceptance command.

Supply one brief in `inputs.problem_brief` or `inputs.extra.problem_brief`. The host freezes the objective, list of hard constraints, measured target, relevant physics summary, and any optional `profile_summary`, `roofline_gap`, `runtime_stack`, or `falsified_leads` for the proposer, writer and factual reviewer. Direct `inputs.problem_brief` rejects unknown or forbidden keys at admission, whereas nested `inputs.extra.problem_brief` projects only those allowed fields and structurally strips nested forbidden keys (factual neutrality of supplied prose stays operator-owned). The four extended fields are admitted only through an explicit brief, never via un-admitted flat `inputs.extra` fallback. An explicitly briefed `blind_problem_brief` proposer remains strictly offline and tool-less (`text-only`) without workspace access. For workflows that explicitly opt a read-only offline leaf into `inputs.extra.leaf_projections.<leaf>: fact_rich_narrative_blind`, the host delivers the same frozen `problem_brief` alongside a read-only `.git`-free, `.ergora/`-free pinned `repo_view` over Task MCP (`write=[]`, `shell=False`, `network=[]`) while stripping upstream author narrative, operator evidence, context files, source excerpts, and prior trial ledgers; preset-locked `blind_problem_brief` leaves cannot be widened into `fact_rich_narrative_blind`. Keep development limits separate under `inputs.extra.hard_constraints.slice`.

### Evidence for advancing the incumbent

Authorize measurements with a top-level `measurement_contract`. Set a positive integer `shot_limit`, named nonempty JSON objects under `configurations` and the fields `workload_digest`, `hardware_class`, `scoring_window_digest`, `comparison_policy_digest`, `metric`, `unit` and `direction` (`at_most` or `at_least`). Use lowercase SHA-256 digests. Admission freezes each configuration and the verifier. Trial workflows reject `loop.feedback_node`.

Set `acceptance_command.argv` to the absolute Python interpreter running Ergora, `-I`, `-B` and the absolute path of a regular `.py` script outside the checkout without symlinks. The offline script reads the contract at `ERGORA_MEASUREMENT_CONTRACT`. The default `pinned_local_verifier` emits a complete measurement JSON object on stdout. A remote `provider` requires a matching host-supplied `MeasurementProvider` to collect the original Job by UID. The script also reads `ERGORA_MEASUREMENT_RECEIPT` and emits `{"measurement_ref":"<SHA-256>"}` after verification. Naming a provider alone cannot provision a remote Job.

Load trusted host Python code with `--measurement-provider "$PROVIDER_DIR/collector.py:build"`. Use an absolute path to a regular file outside the candidate workspace, without hard links, symlinks or symlinked ancestors. Select an instance or a zero-argument factory. With `--measurement-provider-config`, the factory receives one JSON object from an external regular file or inline JSON. Keep secrets out of command lines. The instance must have a string `provider` matching the contract and implement `submit`, `lookup`, `cancel` and `collect`.

Supply the flags on `start` and repeat them on subsequent `advance` (including `--retry-failed`), `decide` (including `extend`) and `stop` commands. The run does not store loader arguments. Preview disallows loading host code.

`collect` may return `host_summary_markdown` alongside `receipt`. Omit it, use null, or supply nonblank UTF-8 text up to 16 KiB without NUL characters. The host seals the original bytes at readback. The reviewer and later writers can use Task MCP to list `experiments/r1/m1/` and read `host_summary.md`. Name collisions add a leading underscore. The summary carries `authority_effect=none` and cannot certify a metric or clear a blocker.

For comparable measurements the ledger records the paired means `score` and `comparator_score`. The signed `delta_score` is the candidate mean minus the comparator mean. A negative delta indicates improvement for `at_most`.

Check `requested_isolation` and `effective_isolation` on the receipt. A `pinned_offline_verifier` reads only the staged measurement inputs and cannot see the candidate checkout. A [`read_only_detached` packager](#forge-and-its-host-check) can inspect a detached snapshot. Both profiles block sockets, writes and truncation on Linux, including under `landlock_v1_seccomp`. Ordinary acceptance requires Landlock ABI 4 or higher and seccomp.

The writer returns `{"measure_request":{"candidate_commit":"<full OID>","configuration_ref":"<name>","purpose":"trial"}}` in the `artifacts.response` string. The host verifies the clean commit, pins it at `refs/ergora/trials/<run_id>/r<round>/m<ordinal>` and atomically records the debit, pending measurement and intent before sending. Reconcile an uncertain send by its original operation. Never resubmit it. An `external_wait` records an existing handle and provides no proof of a result.

A settled `trial` reopens the writer in a new attempt against the same comparator. A clean return to the incumbent before final delivery can skip review if no effect or challenge remains unresolved. The archive records why and carries no approval. A `milestone`, an approved regrade and final delivery each require fresh blind review. Two comparable misses in a cohort trigger one `stagnation_advisory`. Memory, numerical and infrastructure failures are tracked separately.

For a measured candidate, copy `measurement.receipt_sha256` from the Reviewer Factual Manifest into `measurement_ref`. It identifies the host-verified receipt for this round, candidate and comparator. Writer claims and the verifier's stdout digest cannot supply this reference.

The reviewer supplies `candidate_disposition`, `measurement_ref`, `measured_delta_summary` and `falsified_constraints` in `artifacts.response`. The host verifies the candidate, comparator, workload, quality, unprofiled paired samples and cleanup against the authenticated receipt and computes the gain. A verified gain can `advance_incumbent` with `request-changes` below target. A conclusive failure can `discard_to_incumbent`. Use `diagnostic_only` on unchanged HEAD, with human acceptance at final delivery. A null reference is allowed only without a measurement or advancement. Unverified observations, timeouts, missing receipts and infrastructure failures preserve the candidate for inspection and prevent automatic approval.

In `amendable_rules`, each eligible rule ID declares its `kind` (`comparison_noise` or `parity_tolerance`), `tolerance` and `replacement`. The writer or reviewer can attach an `assumption_challenge` and `salvageable_candidate`. Only authenticated contradictory controls for that rule, contract and candidate can open `pending_decision.decision_card`, at most once per sprint. After inspection, run `ergora run decide RUN_ID amend_contract --decision-id ID` or use `reject_challenge` to keep the verdict. Amendment preserves the observations and creates a versioned contract for regrading or a matched remeasurement within the remaining grant. Safety checks, time and shot limits still apply.

## Forge and its host check

Install `template-forge` and give Autopilot a clean Git workspace. The offline author `root/author-and-pack` can prove unchanged reuse, simplify an existing package or deliver a pinned closure. Keep rationale under `notes/` in the evidence drop. The independent offline auditor `root/adversarial-stress-auditor` initially sees host observations and an opaque inventory of submissions. It can request specific raw items. Author tests remain exploratory. Neither commentary nor a favorable review can certify the product.

1. At startup configure a trusted `acceptance_command` with `isolation: detached-worktree`. Verify the materialized package, dependencies, locks and effective permissions at the clean writer commit. On success return an untruncated JSON object on stdout containing `product_inventory` (the installed product pin map) or its canonical `product_inventory_sha256`.

    For data-only inspection, set `read_only_detached: true` inside `acceptance_command` and use the exact host `sys.executable`, `-I`, `-B` and an absolute external Python script as `argv`. Admission pins the script. Stage a complete library first because no path is writable. Landlock ABI 1–3 relies on read-only seccomp for network denial. ABI 4+ adds Landlock TCP controls. Ordinary acceptance still requires ABI 4+. Packaging cannot authorize trial measurements.

2. Supply a trusted Python `counterfactual_provider(scope)` through Autopilot's `StartOptions` or on advance, decision or retry. The host supplies `run_id`, `round`, writer `leaf`, `attempt`, `head`, `workspace_sha256` and `product_inventory_sha256`. Construct a [`ComparisonManifest`](../../src/ergora/improvement/template_forge_eval.py) for that subject with independently staged arms, frozen cases, grant, runtime, grader and budget. Return `HostComparison(manifest, stages, key, runner=runner)` or supply `archive=original_bytes` for the matching authenticated execution. Keep the key, hidden controls and grader outside agent grants. The [host fixture](../../tests/fixtures/autopilot_support.py) illustrates the interface with a synthetic workload.
3. The scheduler verifies the detached capture and the current clean HEAD before reserving an auditor ticket or freezing its input. It records the comparison request and reserves wall time before execution. A CLI run without a host provider or matching sealed check stops at `host_check_required`. Supply the missing check through the host API. A failed comparison requires revision or abort. Ordinary human approval cannot replace `template-forge.counterfactual`.

Keep the original grader logs through settlement. Recovery charges an outstanding reservation once and reopens the original sealed archive. If the grader's process tree lacks confirmed cleanup, the run stays in `needs_reconciliation` even after STOP. Resume with the original cleanup receipts and comparison evidence. The scheduler never resends a recorded comparison request.

The auditor checks the package, reuse proof, controls and a matching `host_verified` receipt with `certifies_candidate=true`. Settlement, cold inspection and handoff verify the dispatched and latest receipts against the original archive, comparison manifest, verdict, winning arm, inventory and digests. A different archive with identical inventory, a later failure in scope or an earlier attempt at the same HEAD cannot certify this attempt. RSI publication and retry must identify that same winning product. Human adoption remains separate.

A composed check resolves one transitive writer from the frozen graph. Revisions restart the affected writer and its required reviews. Forge returns to `root/author-and-pack` with the same dossier and no new discovery.

## Optional design council

Use `ergora-design-council` for independent proposals before a new workflow, topology change or redesign of authority, isolation or verification. Without a dossier, preview and `run_started` may recommend it before author spend. The advice requires no acknowledgement. With a Forge configuration and detached verifier in `forge.yaml`, choose one of the following starts.

```bash
ergora run start forge.yaml --preview
ergora run start forge.yaml --with-design-council
ergora run start forge.yaml --evidence-file ./design-dossier.json --no-advance
```

Preview runs no agents, performs no research, creates or mutates no state, and reports read-only Linux Landlock ABI / acceptance sandbox enforcement diagnostics alongside the resolved plan. The composed start runs the council before freezing Forge. For a separate run, use `workflow: ergora-design-council` and retain the file at `design_dossier.path`. Supply that file through `--evidence-file`. Import verifies the dossier digest, original project, receipts and source evidence even if the file was renamed. Writer and council runs reject whole dossiers and untrusted research documents in task inputs, context, carried blockers and operator feedback. An unavailable family or a failed council stops composition.

The two read-only inspectors use distinct model families. After Skill selection, filtering, spill and fitting, the host compares `common_premise_digest` across the actual brief, repository OID, authorized inventory, grants and neutral card digest. Critics receive no peer responses or default lesson recall. `--council-neutral-lessons` allows identical factual cards. Compare deletion and reuse with existing helpers, installed tools and maintained packages. Record official versions, fit, maintenance, licensing and offline availability before proposing new infrastructure.

For a focused second exchange supply `--council-disputes disputes.json`. Use `--council-round-one FILE` to reuse an opening dossier. Each claim covers `authority`, `correctness`, `capability` or `cost` and cites a committed file, research snapshot reference or proposal output digest. Keep the original proposals and any remaining disagreement.

```json
[{"category":"authority","claim":"Check which step needs write access","references":["README.md#L1"]}]
```

`--council-url` and `--council-query` request optional public research on the host. Outbound filtering stays active even with private-enabled defaults. Bounded excerpts retain their URLs, snapshot references and truncation markers. Web evidence stays `untrusted_external_evidence` with `execution_authorized=false`. The dossier grants no control over commands, graders, permissions, budgets, destinations, credentials, keys, trust anchors or adoption.

| Material and effective writer isolation | Handoff |
|---|---|
| No web evidence | Continue under existing grants. |
| Web evidence with filesystem, credentials and egress enforced | Attach the sealed dossier to the writer. |
| Web evidence with advisory isolation, including `current-container` | Inspect the dossier and policy at the pre-writer `node_checkpoint`. The decision binds both. |
| Same advisory policy with explicit `--trust-advisory-writer-egress` | Continue with recorded residual risk. Advisory shell egress stays advisory. |


## 2. Default Automation, Concurrency, Timeout Semantics, and Checkpoints

By default:

- Every read-only DAG leaf runs automatically (`default_gate: auto`) through frozen manifests (`prepare-manifest`) and per-leaf inputs (`prepare-from-manifest`), verifying structured results and SHA-256 receipts through `agent_runs.inspect_run` and passing upstream evidence bodies to downstream leaves.
- Independent ready DAG branches can execute in parallel up to `budget.max_concurrency` (bounded by the frozen workflow graph's dependency edges and per-ancestor concurrency limits).
- Admission and the run-start event record both `configured_max_concurrency` and `effective_max_concurrency`. The TUI shows the effective limit. Dependencies may further reduce parallelism.
- Set `budget.min_leaf_start_seconds` from 0 to 3,600 (default 0). Only the explicit operator setting enforces a start floor. With less time remaining, the leaf stays pending and the run pauses before booking an attempt. Choose `extend --wall-seconds N` if offered, or abort. An extension does not renew a booked attempt. A reopened writer gets at most the approved increase, subject to its original leaf cap. All active time and measurements already spent remain charged.
- When you omit the mode, each read-only leaf uses `task-mcp` if the host, SDK and selected backend support it. Otherwise admission explains the fallback to `text-only`. Admission fails if neither mode works, an explicit mode is incompatible, or a required frozen resource cannot be delivered. Strict `blind_problem_brief` proposals stay `text-only`, whereas opt-in `fact_rich_narrative_blind` leaves require read-only `task-mcp` with an authenticated `problem_brief` and a pinned `.git`-free, `.ergora/`-free repository view (without widening sibling modes or repository grants). Authorized writers use `workspace-task-mcp`. In `task-mcp` mode, oversized upstream leaf responses automatically spill into sealed read-only external artifacts so downstream synthesis and review leaves can page or query them through `ergora_task` without hitting `PromptCapacityError`.
- Output resets the idle timer. The default inactivity limit is 1,200 seconds. For Codex `persistent` it follows the effective hard deadline unless the operator sets an explicit limit. Engineering review leaves also default to a 3,600-second hard cap, including when selected by installed workflow ID or embedded as a template.
- Set `leaf_timeout_seconds` and `inactivity_timeout_seconds` independently in `routing.node_overrides`. A leaf inherits each omitted field from its nearest enclosing override, then the explicit run `budget`, the enclosing workflow default, and finally the global default. Ancestor entries accept timeout fields only. For example, `root/review` can set the subtree's idle limit while `root/review/correctness` sets its own hard cap. An explicit `budget.wall_seconds` grant of 10–86,400 seconds permits explicit leaf and idle limits through that grant. Native Autopilot dispatch above 3,600 seconds requires the Linux same-boot clock and binds the booked deadline to the attempt, round, leaf and prepared input. An omitted wall keeps the 3,600-second ceiling on explicit fields. When a node selects an explicit pair across these layers, the idle limit must fit the hard cap.
- Inspect `admission.resolved_timeouts` for the value and source of each leaf setting. Each dispatch also checks the remaining run wall time and any Job intent deadline. Recovery of an in-flight attempt retains its original deadline. Job tools enforce their own submitted timeout and the remaining runtime grant. They do not expose streaming output activity, so admission rejects node-level idle overrides for those tools.
- Reviewer leaves default to `review_requirement: required`. Only a required reviewer’s `request-changes` verdict triggers automatic revision. Autopilot carries the feedback into the next round if `budget.max_rounds` allows it.
- Set `loop.revise_from` to a full leaf path to rerun that leaf and its dependents after review. A metric loop must rerun its feedback leaf. A workflow with trial roles must rerun the writer and reviewer against the current incumbent. If a retained required reviewer requests changes, the final checkpoint offers an operator decision. Benchmark rounds run fresh measurements.
- For a conditional restart, declare `revise_routes` on the root workflow or under `loop`. For example, `{"source":"root/check","default":"root/plan","routes":{"local":"root/edit"}}` reruns the edit and its dependents when the original check result supplies `artifacts.revise_route = "local"`. JSON null selects the default. An unknown route fails the run. Every target must rerun the source and feedback producer, preserve blind leaves and include the writer and reviewer of any bound trial.
- Custom roots can declare `stop_on` with a read-only producer and allowed dispositions. The host verifies `stop_disposition` and `evidence_refs` before stopping without a writer, approval or handoff. In `troubleshoot-loop`, `root/develop` investigates and addresses the problem and `root/review` checks the result independently.
- `auto_accept: true` requires at least one `required` reviewer and an explicit `approve` verdict from every required reviewer. An `advisory` verdict can inform the operator without triggering revision or blocking auto-acceptance. Malformed advisory verdicts appear as `unknown` with a contract gap. Handoff still verifies every executed reviewer’s receipt.
- By default, the run pauses at `final_accept` (`status: awaiting_acceptance`) with a structured `acceptance_report` so the operator performs final sign-off.

### Host-frozen acceptance checklist

For multi-requirement milestones (such as `dev-loop` or `troubleshoot-loop`), optionally declare `inputs.acceptance_checklist` as a non-empty list (up to 64 items) of plain strings (normalized to `item-1`, `item-2`, ...) or mappings with `id`, `requirement`, and optional `verification`:

```yaml
inputs:
  acceptance_checklist:
    - id: req-api
      requirement: Reject invalid payload shapes fail-closed at admission
      verification: pytest tests/test_acceptance_checklist.py
    - Keep zero overhead when inputs.acceptance_checklist is omitted
```

Admission validates the list fail-closed (rejecting empty lists, duplicate IDs, blank requirements, unknown keys, or oversized payloads) and freezes `initial_context.acceptance_checklist` with `admission.acceptance_checklist_sha256`, which is re-verified on cold resume and receipt checks. The host projects `Acceptance Checklist (Host-Frozen, Read-Only):` into non-blind writer and reviewer tasks while excluding strict `blind_problem_brief` and `fact_rich_narrative_blind` leaves. When admitted, a required reviewer cannot obtain an accepted `approve` verdict unless `artifacts.response` encodes a JSON object with `checklist_results: [{"id": "...", "status": "passed"|"failed"|"unverified", "evidence": "..."}]` covering every admitted item ID with `status: "passed"` and non-empty `evidence` (no missing, duplicate, unknown, `failed`, or `unverified` entries); otherwise the host blocks approval fail-closed with a `review_contract_gap` (`kind: "acceptance_checklist_incomplete"`). Omitting `inputs.acceptance_checklist` adds zero overhead and preserves existing reviewer behavior.

To pause before or after a compiled Agent leaf, or at both points, configure `human_gates` or `checkpoints` in your config or pass `--human-gate` at launch:

```yaml
project: demo-opt
workflow: training-optimization-loop
goal: Profile and review optimization candidates
budget:
  wall_seconds: 1800
  inactivity_timeout_seconds: 600
  leaf_timeout_seconds: 900
  max_concurrency: 2
  max_rounds: 3
  checkpoint_ttl_seconds: 3600
human_gates:
  - execute
  - final_accept
checkpoints:
  review:
    mode: human
    when: after
inputs:
  context_files:
    - docs/perf-notes.md
```

At launch and during a run, specify a full Agent leaf path (`root/execute`), a unique suffix (`execute`), or `final_accept`. The final checkpoint occurs after the round. Structural joins such as `root/gather` cannot be checkpoint targets.

This example uses each leaf's definition-selected backend, model, and effort. Create `docs/perf-notes.md` in the registered checkout or replace it with an existing repository-relative file.

Restricted Codex leaves ignore user configuration. If it selects a custom provider, Autopilot stops before dispatching any leaf, even when `OPENAI_API_KEY` is set. Pass `--codex-config ./inference.toml` to `run start` or set `routing.codex_config` in the saved profile or config. The flag overrides `routing.codex_config` for this run only. The path must agree with `routing.backend_configs.codex` when present. To choose the built-in provider explicitly, use a file containing only `model_provider = "openai"`. Only inference settings apply. The workflow controls tool permissions. [Codex inference settings](../definitions/workflows/leaf-calls.md#call-a-prepared-leaf)

## 3. Inspect, Stream Progress, Decide, Adjust Checkpoints, and Stop

Status reports a `fencing_epoch` that advances on every committed run update. The first events page returns the latest entries. Pass its `last_seq` as the next cursor to follow new events. The run directory holds the frozen manifest, inputs, round archives and workspace evidence. Use a [complete backup](../architecture/state-migrations.md) to recover the run.

Every paused run emits a pending decision card with a unique `decision_id` and optional expiration timestamp (`checkpoint_ttl_seconds`). Cockpit confirmations, HTTP decisions, and live checkpoint releases bind to the displayed `decision_id`. Owner-backed and external-action decisions require that ID. For ordinary CLI decisions it is optional. Supplying it rejects a decision for a different card. Structured lifecycle events—including leaf dispatch, periodic elapsed heartbeats, parallel branch states, checkpoint pauses, and terminal receipts—are committed to SQLite in per-run sequence order and surfaced through the `events` feed, CLI live progress streaming, and the TUI live Autopilot panel:

Use `ergora run list --project PROJECT` to find the run ID and `ergora run show RUN_ID` for the verified record alone. `ergora run pause RUN_ID` sets a human checkpoint on the first unfinished leaf, before dispatch or after an approved or running leaf. If all leaves have finished, it gates final acceptance. An existing decision stays in place. The checkpoint takes effect when the scheduler reaches it and remains configured for later rounds. Use `advance` for an idle run, `status` to inspect the pending card and `decide` to continue. Use `checkpoint` to change the policy for a specific node.

```bash
# Project live fence, pending gate, remaining grants, and safe next command (read-only)
ergora session next RUN_ID --json

# Inspect state, pending decision card, and leaf receipts (optionally with recent events)
ergora run status RUN_ID --events

# Read structured progress events (dispatch, heartbeats, completions; supports --after and --ndjson)
ergora run events RUN_ID --after 0

# Stream live progress to stderr during start or advance while stdout stays clean JSON
ergora run start --profile opt-train \
  --inactivity-timeout 600 --max-concurrency 2 --stream --stream-format human

# Approve, request targeted revision, or abort the pending checkpoint
ergora run decide RUN_ID approve --decision-id DECISION_ID --note "Proceed"
ergora run decide RUN_ID revise --decision-id DECISION_ID --note "Include batch=8 variance"
ergora run decide RUN_ID abort --note "Switching workload"

# Dynamically add or remove a leaf checkpoint under the original run identity
ergora run checkpoint RUN_ID execute --mode human --when before
ergora run checkpoint RUN_ID execute --mode auto --decision-id DECISION_ID

# Continue a run launched with --no-advance, or halt any active/paused run immediately
ergora run advance RUN_ID --stream
ergora run stop RUN_ID --reason "Operator halted experiment"
```

Exit-code and failure-reporting semantics across `start`, `advance`, and `status`:

- **`start` and `advance`**: exit with code **`1`** when the resulting run status is `failed` or `expired` in both `--format json` (default) and `--format human`, while still emitting the complete JSON run payload on `stdout` in JSON mode. When `--stream --stream-format human` is enabled, failure and expiration events also include bounded, sanitized `error=...` details on `stderr`.
- **`status`**: purely observes an existing run and exits with code **`0`** whenever the run state is read successfully (in either `--format json` or `--format human`), even when that run's recorded status is `failed` or `expired`.

## 4. Terminal Cockpit and Typed Run Controls

Use explicit typed CLI subcommands (`ergora run status`, `ergora session next`, `ergora run decide`, `ergora run checkpoint`, `ergora run note`, `ergora run stop`) or attach directly inside the terminal cockpit (`ergora ui terminal --run RUN_ID`):

```bash
ergora session next RUN_ID --json
ergora run checkpoint RUN_ID flow/map --mode auto --decision-id DECISION_ID
ergora run note RUN_ID --note "Keep baseline memory budget unchanged"
ergora ui terminal --project demo-opt --run RUN_ID
```

Checkpoint edits that release a currently paused decision card always require the displayed `--decision-id` (`decision_id` in HTTP/Web); future-only checkpoint edits can omit it. Inside `ergora ui terminal`, `/autopilot` and `/card` project the fenced `engine.project_session_next` state without bilingual chat parsing, while persistent sessions under `$ERGORA_HOME/autopilot/sessions/` remain inspectable read-only.

## 5. Web Console Autopilot Dashboard

The local Web Console (`ergora ui web`, see [Web Console](console.md)) exposes the same Autopilot state and session inspection over `/api/autopilot/*`:

- **Run list, profiles, and live detail**: manage saved profiles (`/api/autopilot/profiles`), launch or browse Autopilot runs by project (`GET` / `POST /api/autopilot/runs`), and inspect node progress, concurrency status, fenced `projection`, and leaf receipts (`GET /api/autopilot/runs/{run_id}`).
- **Checkpoint approval cards**: when a run pauses at a leaf checkpoint or `final_accept`, the dashboard renders the pending decision card with actions intersected against `projection.permitted_actions` and bound to the exact `decision_id` compare-and-swap token (`POST /api/autopilot/runs/{run_id}/decide`).
- **Live control**: advance runnable runs when permitted (`POST /api/autopilot/runs/{run_id}/advance`), toggle `human`/`auto` checkpoints with the displayed `decision_id` when releasing an active pause (`POST /api/autopilot/runs/{run_id}/checkpoint`), and trigger immediate `STOP` (`POST /api/autopilot/runs/{run_id}/stop`) without waiting on an in-flight leaf. Submit `{"retry_failed":true}` to the advance endpoint to retry eligible failed leaves.
- **Session inspection panel**: inspect saved Autopilot session bindings and historical transcripts read-only (`GET /api/autopilot/sessions`, `GET /api/autopilot/sessions/{session_id}`) and jump directly to bound runs.
- **Search-Path trajectory view**: inspect per-run lineage, rejected candidates, failed attempts, reviewer verdicts, alternatives, waits, debits, retry-vs-exploration counts, and surface coverage on demand in the run detail panel via the read-only trajectory endpoints (`GET /api/autopilot/trajectories`, `GET /api/autopilot/runs/{run_id}/trajectory`); stale views invalidate automatically when the selected run or fence changes. Export the same bounded read-only dashboard offline with `ergora exp trajectories --html FILE` (which discloses partial/truncated windows explicitly), and inspect five-surface passive telemetry with `ergora exp telemetry --window 50 --json`.

All mutating `/api/autopilot/*` requests retain the Web Console's same-origin check and `X-Ergora-Request: 1` guard. For reproducible wheel builds and verified copy-mode local or SSH rollouts (`UV_LINK_MODE=copy`, `MULTI_NLINK=0`, isolated `python -I` site-packages origin and wheel `RECORD` checks, `ergora doctor`, and dynamic preset installation into a writable `--home`), see [Upgrades](../install/upgrades.md) and run `python3 scripts/ci/release_deploy.py --build --install-local` (and optionally `--ssh TARGET` using OpenSSH SFTP staging; `--build` requires `git` and `build`/`setuptools`/`wheel`, and deployment requires `uv` and a writable state home).

## 6. Proposal-to-Execution Handoff and Evidence Return

Export an accepted proposal and give the receiving project its handoff ID. After authorized work finishes, attach its evidence and verify the returned packet path.

```bash
ergora run handoff export RUN_ID --kind training-experiment
ergora run handoff list RUN_ID
ergora run handoff inspect RUN_ID HANDOFF_ID
ergora run handoff attach-evidence RUN_ID HANDOFF_ID \
  --evidence-file ./artifacts/paired-ab-report.json --correctness passed
ergora run handoff verify PACKET_PATH
```

Use `--kind development-work` for a development proposal. The commands return JSON, and `verify` exits 1 if the packet is stale or mismatched. `--correctness passed` records operator attestation. The formal runner's original acceptance remains the source for trusted execution evidence.

The CLI uses the `ergora.autopilot.handoff` APIs below.

1. **Export a cryptographically bound handoff bundle (`export_execution_handoff`)**:
   - Accepts only runs in a verified terminal accepted state (`status == "completed"` with a matching accepted `acceptance_report`). Any `awaiting_acceptance`, `aborted`, `stopped`, `running`, or `needs_reconciliation` run is rejected fail-closed.
   - Re-verifies the frozen workflow manifest and every recorded leaf receipt's SHA-256 against its on-disk `result.json` via `agent_runs.inspect_run`, failing closed if any receipt is missing, symlinked, or tampered.
   - Supports two explicit target kinds, both hard-pinned to **`execution_authorized: false`**:
     - A `training-experiment` handoff binds the accepted run, frozen manifest, verified leaf receipts, proposed workload and budget. Its `experiment.json` scaffold records `contract_approved: false`. Authorize the benchmark Job separately. [Bounded rounds](../training/controllers.md)
     - A `development-work` handoff binds the run ID, verified planning, contract and review receipts, repository-relative `allowed_paths`, acceptance criteria and constraints. Prepare and authorize the draft in the project’s development workflow. Ergora can collect standalone review materials and run registered candidate checks. [Review materials](../review/materials.md) · [Candidate checks](../development/run-and-recover.md#run-registered-fixed-checks-on-an-exported-candidate)
   - Writes an immutable canonical JSON bundle with `handoff_sha256` atomically under `$ERGORA_HOME/autopilot/runs/<run_id>/handoffs/<handoff_id>.json` (and an optional validated `output_dir/handoff.json`). Use `list_handoffs` and `inspect_handoff` to verify stored bundles on read.

2. **Attach real execution evidence and feed the next round (`attach_execution_evidence` / `verify_evidence_packet`)**:
   - After an operator explicitly runs and validates the experiment or development work unit through the applicable training or project development workflow, pass an `EvidenceSubmission(evidence_files=..., correctness_passed=..., metrics=..., summary=...)` to `attach_execution_evidence(state, run_id, handoff_id, submission)` with regular evidence files (non-symlink across the entire ancestor chain, `<= 4 MiB` each, bounded count) and finite JSON `metrics`.
   - Every evidence packet explicitly records `"evidence_trust_level": "operator_attestation"` and `"operator_attestation": {"correctness_passed": ..., "verified_by_training_readback": false, ...}` in both the packet body and `next_round_inputs["extra"]`, making clear that `correctness_passed` is caller-supplied operator attestation and SHA-256 verifies file integrity only—not independent training-runner readback.
   - Atomically writes an immutable `evidence-<id>.json` packet under the run's `handoffs/` directory and returns a ready-to-feed `next_round_inputs` payload (`context_files` for repo-relative UTF-8 artifacts + `extra` binding exact `handoff_id`, `handoff_sha256`, `evidence_sha256`, `correctness_passed`, `evidence_trust_level`, `operator_attestation`, and `metrics`) that can be passed directly into `ergora.autopilot.policy.profiles.normalize_config(...)` and the next Autopilot round.
   - `verify_evidence_packet(packet_path)` independently re-checks the packet digests, `next_round_inputs` bindings, and every referenced evidence file's on-disk SHA-256 and non-symlink status.

## 7. Security and Permission Boundaries

- **Zero secrets in configs and metrics**: Autopilot rejects credential-named keys (such as `api_key`, `token`, `secret`, `password`, `authorization`) anywhere in configs, saved profiles, or attached evidence metrics, rejects YAML anchors/aliases, rejects non-JSON native types and non-finite `NaN`/`Infinity` numbers, and refuses symlinked paths.
- **Repository-contained inputs**: `inputs.task_file` and `inputs.context_files` must be ordinary repository-relative paths with no `..` traversal or intermediate symlinks. The limits are 64 KiB per file and 256 KiB total for inline material. Eligible context overflow uses a run-owned artifact handle.
- **No silent privilege escalation**: By default, Agent calls execute within read-only leaf admission (`task-mcp` when supported, or `text-only` as explicit fallback). If a workflow reaches a leaf requesting workspace `write` or `shell` permissions without explicit `--workspace-dir` authorization on an approved clean Git worktree, Autopilot fails closed with `workspace_handoff_required` and offers the abort action. Passing `--workspace-dir` authorizes only the declared workspace executor leaf under `workspace-task-mcp` while keeping planning and review leaves read-only. Search requires its own [explicit grant](../definitions/workflows/permissions.md) and Task MCP. Review and blind leaves remain offline. A granted job tool can execute its frozen request. Graphs containing `choose-agent` or `verify-fixed-check` nodes fail closed at start and should run via `ergora workflow plumbing run`.
- **Handoff authority**. Exports record `execution_authorized: false`. The receiving project authorizes a benchmark Job or candidate check under its own grant.
- Autopilot and the Supervisor enforce the frozen per-leaf timeouts, run wall budget, concurrency, round count and checkpoint TTL.
- **Non-blocking live control and lost-parent recovery**: `stop` and `checkpoint` update run control state without waiting on in-flight leaf processes; `stop` signals active leaves through `stop_requested` (`stopping` → `stopped`) and permanently blocks further `advance`. Before spawning any leaf backend, Autopilot persists the exact `agent_run_id` and `input_digest` (`status: dispatched`); if the driver process exits unexpectedly, a later `advance` inspects only that original attempt and holds `needs_reconciliation` rather than blindly dispatching a duplicate backend process.

[Bounded rounds, Job grants and metric feedback](../training/controllers.md)

## Route and recover review leaves

For `engineering-review`, set `inputs.extra.review_scope` independently of the file list in `inputs.extra.scope`. Admission freezes the mode and each reviewer sees it in the task.

- `static-only` is the default for reviewer-only workflows. Missing logs, unverified historical benchmarks and pre-merge plans go in `limitations` or a non-blocking P2 note. For verification claims, block only fabricated receipts or a demonstrably false assertion in the change or handoff that this exact commit already passed CI or integration review.
- `verified-ci` requires reviewers to request changes if any required verification or CI receipt is missing or unverified, or any test/CI pass claim lacks exact-candidate check output.

In either mode, a P0/P1 needs proof from the frozen repository, pinned dependencies, language semantics or check receipts. Local patterns alone cannot establish how an external platform, CI service or unavailable runtime behaves. Record such uncertainty in `limitations` with a one-line verification command.

Read-only parallel reviews use the workflow concurrency limit by default, up to eight. Engineering review can run all four axes at once. Write-capable workflows default to two. Explicit limits take priority. Admission diagnostics show `isolation_degraded` when observed isolation falls below the request. Check run status for downgrades detected by the worker.

Check [review tier selection](../review/invoke-and-aggregate.md#choose-the-engineering-review-tier) before setting leaf overrides. With `budget.max_concurrency: 2`, the full four-axis workflow dispatches `architecture` and `correctness` first so both default providers can warm their caches, followed by `code-quality` and `test-quality`. All four reviewers are required and independent.

Each reviewer returns a JSON object in the `artifacts.response` string with `findings`, `evidence` and `limitations`. Finding `file` values use canonical repository-relative paths without a `repo/` prefix (never opaque `operator-evidence/...` URIs), using logical attachment basenames or `""` (at line `0`, displayed under `(general)`) only for non-repo packet items. The human CLI merges display rows only when file, line, severity, summary, fix and trigger match exactly. It lists the reporting leaves and run IDs and warns about malformed findings. Each original decision and summary remains separate.

Set `routing.node_overrides` by compiled leaf path. An entry such as `root/review: {backend: codex, model: YOUR_MODEL_ID}` selects that leaf’s backend and model. Use a path from the expanded workflow and a model supported by the selected backend.

For a preset with runtime `review-leaves`, defaults are 3,600 seconds for the run, 1,200 seconds of inactivity and one round. Use `ergora run start CONFIG --review-packet DIR` with the directory containing `packet.json`. This is the output of `ergora review prepare`, or the `material/` subdirectory from `ergora review collect`. Autopilot verifies the packet digest and freezes the requirements, evidence and diff using the evidence limits above. It also freezes the text of each selected unchanged context blob. The packet index records its path, revision, SHA-256 and attachment name. To freeze the packet head’s local Git commit, append `--repo-view` after `CONFIG --review-packet DIR`. Before `CONFIG`, use `--repo-view=packet-head` so the option has an explicit value. A profile can request the same view with `inputs: {repo_view: {commit: packet-head}}`. An explicit `--repo-view COMMIT` accepts a full local commit OID independently of a packet. For PR reviews, keep `inputs.repo_view.paths` omitted when the committed ordinary-file tree fits the repository-view bounds (at most 4,096 files and 128 MiB, excluding symlinks and submodules), or set `paths` broad enough within those bounds to include all relevant source, configuration, and script trees rather than only diff-adjacent directories, so read-only reviewers can `grep` for cross-directory peers and protocol literals.

A reviewer can finish its attempt with an invalid reply. At final acceptance, look for `review_contract_gap` and inspect `review_contract_diagnostic`. A JSON syntax error includes the line, column, character offset and an escaped excerpt. Human status and the standalone report may show `[recovered preview — malformed JSON; non-authorizing]` for a single outer code fence or a literal `\xHH` in prose. A preview supplies no finding ID, cannot establish approval and leaves all prior blockers in place.

If the decision card offers `retry`, use its displayed ID. Autopilot checks the original receipts again and retries only the affected read-only reviewers in the same round. Completed siblings retain their receipts and the run keeps its remaining budget. This needs durable native receipts for every completed leaf. Owner-backed runs, other integrity failures and retained consumers of a replaced reply prevent this retry.

If the replacement hits a provider quota, use the new decision card to authorize a fallback. The replacement keeps the original diagnostic. Replay verifies each attempt against the provider authorization in effect when it was dispatched.

```sh
ergora run status RUN_ID --format human
ergora run decide RUN_ID retry --decision-id DECISION_ID
```

After a failed read-only Agent leaf, use `ergora run advance RUN_ID --retry-failed` to start a fresh timeout window for each eligible leaf. The remaining run wall budget caps the new window. Verified completed siblings keep their original receipts. A partial review remains incomplete. An intact audit that proves a gap in required workspace reads yields `incomplete_evidence_delivery`. Missing or altered audits place the run in `needs_reconciliation`.

### Change budgets and interrupted attempts

Development loops accept optional path prefixes in `inputs.extra.scope` and a full local commit ID in `review_base`. The host measures all committed changes from the round start, initial baseline and optional review base. Scope describes the intended work. It does not filter the totals.

```yaml
inputs:
  extra:
    scope: [src/, tests/]
    slice_budget:
      warning:
        round: {files: 30}
    hard_constraints:
      slice:
        cumulative: {prod_changed: 1800}
```

Use `round`, `cumulative` or `mr` (requires `review_base`). For `prod_changed`, `total_changed`, `files` and `patch_bytes`, advisory defaults are 600, 1200, 12 and 100000. Warning defaults are 1500, 2500, 25 and 150000. Exceeding any one triggers the level. A direct scope map in `slice_budget` overrides advisory values. Use named `advisory` and `warning` rows to tune both. Patch bytes include binary patches and full object IDs. Text totals exclude unknown binary line counts. A pure rename contributes zero changed lines. Edits made during a rename count toward the destination path’s category.

Inspect `change_metrics` in the workspace receipt. Warnings and binding violations also surface as `compaction_advisory` in `ergora run status RUN_ID --json`. Only explicit hard caps block acceptance, including when measurement fails. For indivisible work, use `ergora run decide RUN_ID approve --waive-slice-budget "reason"` at final acceptance. The decision records the waiver.

Use `workspace/ws-*.md` to check Git facts and command execution metadata. Set `acceptance_command.expose_output` to `true` to include bounded stdout and stderr in the report. Their contents are hidden by default. Exposed output is marked untrusted and cannot certify metrics or clear blockers alone. In the same review turn, list `workspace/evidence-<attempt>/` or `experiments/` with read-only Task MCP and read the raw bytes you need by opaque ID. The inventory omits writer filenames and previews. The reviewer has no access to `notes/`. The host records byte ranges and checks full coverage only for explicitly exhaustive ingestion.

A read-only Agent can retry a transient stream failure once per round. For malformed structured JSON, `budget.max_retries` allows one format repair by default. Both retries keep the original deadline. Writers receive no automatic format retry.

After a driver interruption, run `advance RUN_ID`. Once writer cleanup is confirmed, the host can seal a surviving clean commit or dropped evidence within the remaining budget. The failed attempt stays failed. Capture runs no summarizer and performs no rollback. Inspect the receipt and any external operations before explicitly retrying a writer. If the failure event or run status shows `active_external_submission_warning`, use the watchdog to reconcile the original job. This warning records what the host could see at failure time. Its absence cannot confirm cleanup.
