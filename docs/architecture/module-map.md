# Source modules and ownership

English · [简体中文](../zh-CN/architecture/module-map.md) · [Documentation](../README.md)

The 14 top-level Python packages under `src/ergora/` have the following owners. Both CLI launchers call `ergora.interfaces.cli:main`.

|Package|Responsibility|
|---|---|
|[agents](../../src/ergora/agents/)|Backend adapters, leaf admission, graph dispatch and original Agent Runs and source-bound review requests|
|[autopilot](../../src/ergora/autopilot/)|Checkpointed runs, profiles, operator decisions and handoffs|
|[configuration](../../src/ergora/configuration/)|Project registration, role bindings and trusted verification settings|
|[definitions](../../src/ergora/definitions/)|Agent result schemas, versioned Agents, Workflows and Skills, grants, manifests and prompt rendering|
|[evidence](../../src/ergora/evidence/)|Portable handoff verification, original Agent and Job evidence and MCP cleanup|
|[execution](../../src/ergora/execution/)|Registered fixed candidate checks and their executor|
|[graph](../../src/ergora/graph/)|Ready-node scheduling, bounded LoopNode and STOP fences|
|[improvement](../../src/ergora/improvement/)|Memory, evaluation, retrospective candidates and research|
|[interfaces](../../src/ergora/interfaces/)|CLI parser, HTTP routes, TUI and transport-specific presentation|
|[issues](../../src/ergora/issues/)|Read-only GitHub/GitLab API clients, tracker origin identity and `ergora ops github` inspection|
|[operations](../../src/ergora/operations/)|Backup, recovery and tool diagnostics|
|[review](../../src/ergora/review/)|Review material, review DAGs and source packets|
|[runtime](../../src/ergora/runtime/)|Process supervision, budget clocks, GPU leases and local/k8s JobRunner implementations|
|[storage](../../src/ergora/storage/)|Atomic file and SQLite state, locking and content identity|

## Graph execution

`graph.kernel.RoundPlan` validates the frozen dependency graph, including nested workflow entry and completion. It resolves leaf dependencies, blocked outputs and the scope of a revision. `RoundFrame` binds ports and tracks completed, waiting and active nodes. `run_round` fills available slots in manifest order, checks STOP between submissions and drains the worker pool before returning.

For standalone workflows, `agents.workflows.graphs` owns launch and recovery. `agents.workflows.graph_bindings` applies the selected policy and `agents.workflows.graph_inputs` reconstructs leaf inputs. `agents.workflows.graph_execution` reserves and settles nodes. `agents.workflows.graph_routes` persists operator decisions and `agents.workflows.graph_verification` enforces fixed-check deadlines. Offline inspection uses `agents.workflows.graph_inspection`, `agents.workflows.graph_recovery` and `agents.workflows.graph_followup` to verify original records. Autopilot supplies its own callbacks to the same coordinator.

## Agent calls and owned processes

- `agents.attempts.run_admission` checks the role and input. `runs` invokes the backend. `agents.attempts.run_records` publishes attempt artifacts and `run_inspection` reads them. `agents.sessions.session_dispatch` reserves each turn before `agents.sessions.session_worker` starts. `agents.sessions.session_records` and `agents.sessions.continuations` check recorded authority and parentage.
- `agents.mcp.scope` freezes the read grant. The stdio server in `agents.mcp.server` opens `agents.mcp.view.ResourceView`. Its resource, paging and search modules enforce byte limits. `agents.mcp.audit` verifies delivered ranges and `agents.attempts.run_delivery` binds them to the original attempt and wall budget.
- `agents.repository.repo_views` publishes descriptors. `agents.repository.git_object_store` reads trees through a persistent worker and `agents.repository.git_proxy` authenticates socket clients. Git configuration and object probes share `evidence.git_commands` for owned child cleanup, with the offline command and stream limits from `storage.git`.
- `runtime.process.processes` owns command lifetimes. `process_identity` checks process generations, `process_tree` reaps descendants and `process_streams` bounds output observation. Linux uses `subreaper` and `subreaper_child` for the launch handshake and cleanup receipt. `detached_spawn` keeps the spawning thread alive. `windows_command` assigns the child to its Job before releasing input.

## Autopilot dispatch and evidence

Within `autopilot`, `state._store` owns the fenced SQLite update. `inputs._snapshots` freezes operator inputs, `inputs._grants` verifies external artifacts and `inputs._views` selects the resources each leaf can read. `dispatch._dispatch` recovers unsent attempts. For new work, `prompts._staging` prepares the inputs, `prompts._tickets` books the original grants and `dispatch._invocation` runs the backend outside the coordinator lock.

[Workspace capture](../../src/ergora/autopilot/workspace/receipts/capture.py) collects Git observations, dropped files and independent acceptance results. `workspace.receipts.seal` authenticates the receipt and report. `workspace.execution.rollback` preserves the abandoned commit before reset. `storage.git` runs bounded Git commands and `storage.git_repository` resolves trusted executables and Git metadata.

`settlement._preverify` checks original receipts before locked settlement. `settlement._settlement` advances trials and `settlement._decisions` applies operator choices. `attempts._completion` verifies the final decision for observers and handoff readers. [Handoff verification](../../src/ergora/autopilot/exports/_handoff_receipts.py) binds the original producers to the accepted manifest and the selected attempts.

## Durable external operations

`storage.state.State` opens SQLite in WAL mode with `synchronous=FULL`, foreign keys and explicit transactions. `autopilot.state.external_ops` uses the existing STRICT `external_operations` table. A short `BEGIN IMMEDIATE` transaction commits the run, leaf, attempt, unique operation key, request digest, provider, process identity (PID, start time and boot ID) and fencing epoch. The initial state is `waiting_external` with a null handle. A second transaction binds the returned handle and sets `running_external`. Provider calls occur outside both transactions.

The run keeps its in-flight reservation during WAITING_EXTERNAL. Each operation update compares the previous state and epoch, then increases the epoch. Recovery uses bounded `lookup(operation_key)` only when the handle is missing. Observation commits a terminal state and result together. The graph still verifies original Job receipts, artifacts and GPU release. Operator decisions and their audit events commit together. For workspace executors yielding on queued external jobs, `autopilot.dispatch._external_wait` owns the atomic pause transaction, paused-HEAD verification, pre-pause drop carry-forward, resume context, and observer metering. [Resolve an uncertain submission](../operations/autopilot.md#detached-jobs-and-recovery)

## Data and dependency boundaries

`data/` contains package resources. These include bundled presets and the shared Skill library in `data/presets/skills/`. CI checks for cycles between modules, top-level packages and directories. It treats `__main__.py` as an entry point separate from the root library. Both `storage` and `runtime` have zero outgoing package dependencies. [Component change protocols](component-change-protocols.md)

Import `JobSpec`, `JobHandle`, `JobObservation`, `JobArtifacts`, `JobState`, `JobRunner` and `get_job_runner` from `ergora.runtime.jobs`. Selecting `local` or `k8s` loads the corresponding provider on demand.

`agents.review_requests` binds source packets to Agent Runs. `evidence.agent_sources` reads their artifacts. `definitions.agents` owns result validation. Autopilot verifies Agent receipts in `autopilot.attempts._agent_receipts` and scores Job evidence in `autopilot.policy.benchmark`.

[agents/workflows/flow_map.py](../../src/ergora/agents/workflows/flow_map.py) resolves the original FlowMap producer and validates its source and baseline digests. [agents/tools/workflow_tools.py](../../src/ergora/agents/tools/workflow_tools.py) binds each installed tool to an explicitly granted capability and a unique selected root request before dispatch. [execution/process_monitor.py](../../src/ergora/execution/process_monitor.py) monitors the fixed-check process and its descendants.

[autopilot/coordination/_session_projection.py](../../src/ergora/autopilot/coordination/_session_projection.py) owns the snapshot-consistent run-bound session projection and shared wall/sprint/shot grant accounting (exposed via `autopilot.coordination.engine`), while [interfaces/terminal/session_cli.py](../../src/ergora/interfaces/terminal/session_cli.py) handles CLI parsing and terminal formatting without adding tables or session IDs. [operations/_search_path.py](../../src/ergora/operations/_search_path.py) owns Search-Path trajectory projection and static escaped HTML dashboard rendering (using `definitions.evidence_report.render_static_html_document` and directory-descriptor-pinned `storage.assets.write_atomic_bytes_at`), surfaced through [operations/rsi_observability.py](../../src/ergora/operations/rsi_observability.py) alongside [operations/surface_telemetry.py](../../src/ergora/operations/surface_telemetry.py). [scripts/ci/release_deploy.py](../../scripts/ci/release_deploy.py) packages reproducible wheels from detached worktrees and verifies isolated site-packages origin, wheel `RECORD`, and copy-mode local or SSH deployments.
