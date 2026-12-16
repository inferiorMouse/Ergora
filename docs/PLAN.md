# Current implementation and delivery

English · [简体中文](zh-CN/PLAN.md) · [Documentation](README.md)

Read the root [cooperation rules](../AGENTS.md), this page and the active delivery before repository changes. Reconcile them with the actual branch, working tree and recent commits. Older decisions and results retain their original scope; they do not prove a current feature or candidate.

## Active delivery

[Live reads and event replay](delivery/graph-execution.md#live-reads-and-event-replay) now retry invalidated SQLite queries and stream events through a fixed sequence. The selected Linux source runs passed 640 cases with 183 skips. Git-dependent integration and external confidentiality checks remain open.

[Graph execution and recovery](delivery/graph-execution.md#troubleshooting-controls) now preserve admitted roles, deliver current Job measurements through indirect dependencies and verify diagnostic stops before cancelling siblings. Local source checks cover compact retries, staged pauses and publication recovery. Git-dependent integration remains open.

[Experiment evidence](delivery/graph-execution.md#experiment-evidence) supports read-only inspection, zero-token hints and workspace lessons with fixed expiry. Local native receipts covered admission and assessment. Integration still needs Git checks and live receipts.

[Incident replay](delivery/graph-execution.md#incident-replay-and-progress) covers frozen Skills, capture checks, event paging and retry identity. All seven local replays pass. [Incident decisions](delivery/graph-execution.md#incident-decisions) support signed replay receipts, recovery, human approval, recurrence checks and rollback by active record ID. Eight source suites passed 423 cases and skipped 188 requiring Git.

[Workflow role bindings](delivery/graph-execution.md#workflow-role-bindings) now follow transitive dependencies. The source checks passed 469 cases. Another 460 require Git. File and directory publication passed on NFS with native no-replace rename unavailable.

[Resource and recovery tests](delivery/graph-execution.md#resource-and-recovery-tests) now check byte delivery and run persistence with generated inputs. Source files under documentation directories count toward code budgets. Linux source checks passed 4,606 tests with 20 skips.

[Agent execution and process ownership](delivery/graph-execution.md#agent-execution-and-process-ownership) now separate execution from inspection. All five targeted modules are below 600 source lines. Linux source checks passed 4,307 cases with 20 skips.

[Autopilot dispatch and workspace evidence](delivery/graph-execution.md#dispatch-and-workspace-evidence) now share one bounded Git runner and verify handoffs from the frozen run and original attempts. Linux source verification passed 4,357 tests with 21 skips.

[Concurrent recovery](delivery/graph-execution.md#concurrent-recovery) now preserves detached Job ownership, STOP and committed leaf outcomes across competing writers. The final eight Linux source suites passed 686 tests with two skips.

[Graph coordination](delivery/graph-execution.md#shared-graph-coordination) now uses the same dependency and recovery rules for standalone execution and Autopilot. Custom optimization and benchmark workflows can name their own leaves. Linux source verification passed 4,347 tests with 21 skips.

[Detached Jobs](delivery/graph-execution.md#detached-jobs) support recovery by operation key and audited operator decisions. Linux source verification passed 4,341 tests with 21 skips.

[Run records](delivery/graph-execution.md#durable-run-records) now use SQLite WAL. Local recovery passed. Linux source checks passed 4,311 tests with 21 skips.

[Run receipts](delivery/graph-execution.md#run-receipts) now bind one prompt layout and structured workspace paths. Linux source checks passed 4,322 cases with 21 skips.

[Review and recovery](delivery/bundled-presets.md#review-and-recovery) passed local source checks. Automatic acceptance requires verified resolution of earlier blockers. Read-only retries retain the original evidence and metering.

The [integrated catalog](delivery/bundled-presets.md#catalog-integration) passed 1,248 local source tests across 14 suites, including Skill limits, review planning and workspace recovery.

The [seven-preset catalog](delivery/bundled-presets.md) moves report layouts and flow mapping into optional Skills. [Migration guide](delivery/retired-presets.md)

Development and troubleshooting loops support [opt-in compaction](delivery/bundled-presets.md) per leaf.

Review planning, offline preflight and workspace recovery passed [integrated source checks](delivery/foundation-hardening.md#review-and-workspace-integration).

After an interruption, Autopilot can seal surviving writer evidence and retry a transient read-only stream failure once. [Recovery checks](delivery/graph-execution.md) passed locally.

Autopilot seals [committed changes and review coverage](delivery/graph-execution.md) and requires an audited decision to waive a binding slice budget.

Reviewers can [plan large local diffs](review/materials.md#plan-a-large-review) and inspect test hygiene hints. [Source checks](delivery/foundation-hardening.md#offline-review-plans)

[Architecture checks](delivery/foundation-hardening.md#architecture-boundaries) now enforce package privacy, core dispatch isolation, module size limits, sunset dates and SQLite version ownership.

Autopilot now supports cross-run engineering review, indexed patches and optional reads of the three frozen source views.

Engineering review can freeze [offline preflight evidence](delivery/bundled-presets.md#engineering-review) and recommend an optional security Skill.

Engineering review requires a concrete trigger for each P0/P1. A malformed response or contradictory approval prevents acceptance.

Autopilot accepts large UTF-8 context files, pins explicit blind briefs and reports consecutive measured discards. Follow-up experiments remain an operator decision.

Operators can summarize local archives with `ergora ops aggregate-evidence`. Reviewers can open individual sealed workspace files from the evidence index.

Admission shows each backend sandbox and rejects incomplete provider routing. Observer readback verifies repository delivery and normalizes cache accounting.

Engineering review can rotate its four model assignments. Optimization reviews now accept [longer feedback and sampled evidence](delivery/graph-execution.md#review-evidence-recovery).

Autopilot [verifies host rejections](delivery/graph-execution.md#review-evidence-recovery) before retrying a reviewer and accounts for interrupted attempts.

Frozen repository grants now support [outlines and symbol reads](delivery/bundled-presets.md#read-only-admission). Workspace writers receive a pinned navigation Skill.

[Execution diagnostics](delivery/graph-execution.md#execution-diagnostics) distinguish host prerequisites from Job controls and report normalized provider tokens alongside original attempt evidence.

Engineering review now freezes the verification scope, records unverified external PR-description test/CI prose in `limitations` under `static-only`, specifies canonical `findings[].file` paths, and reports exact duplicate findings once with every source. [Review evidence and dispatch order](delivery/bundled-presets.md#engineering-review)

Autopilot pins project Skills to individual leaves by digest. The starter selects the optimization loop. [Project Skills and optimization presets](delivery/bundled-presets.md#project-skills-and-optimization-presets)

Read-only leaves now choose Task MCP per backend at admission. Report authors generate HTML on request, and the troubleshooting workflow sends the diagnosis Skill only to the diagnostician. [Mode selection and preset checks](delivery/bundled-presets.md#read-only-admission)

Autopilot checks restricted Codex routes before dispatching any leaf. Use `--codex-config` to choose the inference provider for a run. [Provider selection](delivery/graph-execution.md#codex-provider-selection)

The training optimization loop replans from the verified incumbent and retains evidence from rejected trials. Round extensions retain the blind proposal or initial diagnosis where the preset calls for it. Choosing `revise` at final acceptance restarts the full workflow. [Planning and revision](delivery/graph-execution.md#planning-each-round)

Autopilot checks repository identity before granting workspace-derived views and reports incomplete evidence in the capture header. The optimization presets now distinguish exploratory remote measurements from verified adoption. [Workspace checks](delivery/graph-execution.md#workspace-views-and-bounded-evidence)

Autopilot admits paged operator evidence, freezes the review packet head on request and renews failed leaf timeouts within the remaining run budget. Selective revisions retain verified upstream attempts. Evidence readback now requires a digest-matched JSON list, and the Antigravity stream audit verifies indexed pre-execution denials. [Checks and receipt replay](delivery/graph-execution.md#operator-evidence-and-selective-revision)

Autopilot now binds frozen repository views and oversized context to native leaf receipts. Bounded runs expose external-action and budget decisions, and may recall and distill source-bound local lessons. The selected Linux suites passed 1,090 tests and skipped one Temporal CLI case. [Run integration](delivery/graph-execution.md#frozen-inputs-and-run-decisions) · [Source checks](delivery/foundation-hardening.md#run-integration-checks)

The integrated source now includes adapter telemetry, card-bound checkpoint edits, Job cancellation attribution and bounded artifact queries. The selected Linux suites passed 680 tests and skipped five native Windows cases. [Integration checks](delivery/foundation-hardening.md#integrated-source-checks)

Agent attempts now record provider model and token observations with their source digests. Fresh SDK notifications can extend a silent leaf’s inactivity window up to its original wall deadline. [Delivery record](delivery/graph-execution.md#adapter-telemetry-and-inactivity)

The repository Ruff gate covers Python examples and checks complexity in evaluation, retrospectives and RSI policy. Autopilot timing tests use an injected clock for retry accounting and verify native cancellation before the driver settles. [Source delivery](delivery/foundation-hardening.md#evaluation-governance-and-autopilot-timing)

Supervisor chat binds approvals to the displayed decision ID. CLI and HTTP route previews report the selected leaf bindings. Manual research and Skill evaluation remain available after retirement of scheduled research and automated Skill search. Linux source validation passed 2,047 distinct cases with two skips. [Delivery record](delivery/graph-execution.md#operator-decisions-and-route-previews)

The earlier timeout delivery froze hard and idle settings at admission. Parallel review and same-round retry used the original per-leaf grants. All 268 selected timeout, Autopilot and governance tests passed. [Delivery record](delivery/bundled-presets.md#per-leaf-timeout-grants)

Autopilot now archives completed and partially revised rounds in immutable, digest-addressed files. A storage test with 50 archived rounds kept the current state at 27,967 bytes. Recovery and handoff inspection verify the original round bytes. [Delivery record](delivery/graph-execution.md#immutable-round-history)

Task MCP scopes can grant external artifact pages and bounded read-only queries. All 191 selected Linux source tests and 106 additional architecture and CI checks passed. [Delivery record](delivery/foundation-hardening.md#external-artifact-queries)

Local artifact handles now bind external files to packed block hashes. Task MCP uses the shared reader for its existing snapshot pages. The selected Linux source suites passed 374 tests and skipped eight optional integration cases. [Delivery record](delivery/foundation-hardening.md#local-artifact-handles)

Maintainers can check and update bundled definition pins before publication. Native packets and storage observations now share the canonical JSON encoder. [Delivery record](delivery/bundled-presets.md#synchronizing-bundled-definitions)

Diagnostic benchmark prompts identify the raw stdout digest and frozen candidate set. The measurement reviewer receives the proposed card digest and checks its physical evidence before deciding whether to approve. Reviewers also receive the seed measurement and scoring window for cross-round comparisons. Accepted handoffs expose the verified stop reason and incumbent. [Delivery record](delivery/graph-execution.md#benchmark-round-feedback-and-handoff)

Review recovery now checks the original native attempt before retrying. Packet admission supplies frozen context to reviewers and identifies check logs that declare another commit. All 832 selected source tests passed. [Source delivery](delivery/bundled-presets.md#review-recovery-and-source-evidence)

The integrated candidate at `2659786c` passed local site and Linux wheel qualification. Strict MkDocs rendered 80 page pairs. Six installed-wheel groups passed 3,340 tests and skipped 22, covering all 3,362 collected tests exactly once. Ruff, Pyright and the fresh-install smoke checks passed. [Delivery record](delivery/site-and-wheel.md) Links in both languages now lead to the corresponding sections.

The [portability follow-up](delivery/site-and-wheel.md#graph-input-verification-and-supervisor-shutdown) reduced file opens across six graph cases by 56% and verified Supervisor shutdown during socket and PID cleanup. The eight selected Linux source suites passed 707 tests, with one native-platform skip. Hosted Linux and native Windows results for the corrected source remain pending.

The [Job benchmark](operations/autopilot.md) recomputes paired measurements from original Job receipts. Graph leaves share frozen attachments within their own read grants. A completed run can feed a [read-only observer and independent workflow replay](improvement/retrospectives.md). The [source map](architecture/module-map.md) identifies the public job API and the owners in the acyclic package graph.

The [catalog](delivery/bundled-presets.md) now includes seven presets. The template author and required auditor inherit one editable root Skill. Standalone review and candidate checks retain their [execution routes](delivery/development-runtime-removal.md). Earlier [job runner](delivery/job-runners.md) and [prompt measurement](delivery/autopilot-prompts.md) results retain their original scope.

## Contracts to preserve

Historical development records retain the exact plan, candidate, trusted checks and independent review from their original execution. Definitions retain complete ancestor resources and narrowing permissions. Original task/run/intent identities, attempt-before-send, unknown reconciliation, nonrenewable budgets and owned-process cleanup remain with their actual owners. Optional integrations report real availability and supported operations; unsupported capabilities fail visibly.

## Remaining boundaries

- Benchmark scoring requires original Job evidence for the frozen workload and candidate. Real GPU performance and model quality require measurements on the selected target.
- Stored design policy and source material are distinct from executable trusted human gates; general Repeat and unsupported mixed graphs remain separate work.
- Real service recovery, native platform behavior, model quality and GPU workload/performance need their own evidence.
- Source, installed wheel, live services, actual model/experiment behavior and a candidate's own CI certify different scopes.

Use the [task index](README.md), [source ownership map](architecture/module-map.md) and [component protocols](architecture/component-change-protocols.md). Update this page and the active delivery when state, checks, decisions or ownership change. Keep credentials, runtime data and machine-specific paths outside public documents.
