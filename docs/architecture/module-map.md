# Source modules and ownership

English · [简体中文](../zh-CN/architecture/module-map.md) · [Documentation](../README.md)

The 14 top-level Python packages under `src/ergora/` have the following owners. Both CLI launchers call `ergora.interfaces.cli:main`.

|Package|Responsibility|
|---|---|
|[agents](../../src/ergora/agents/)|Backend adapters, leaf admission, graph dispatch and original Agent Runs and source-bound review requests|
|[autopilot](../../src/ergora/autopilot/)|Checkpointed runs, profiles, operator decisions and handoffs|
|[configuration](../../src/ergora/configuration/)|Project registration, role bindings and trusted verification settings|
|[definitions](../../src/ergora/definitions/)|Agent result schemas, versioned Agents, Workflows and Skills, grants, manifests and prompt rendering|
|[development](../../src/ergora/development/)|Review material, review DAGs and source packets|
|[evidence](../../src/ergora/evidence/)|Portable handoff verification, original Agent and Job evidence and MCP cleanup|
|[execution](../../src/ergora/execution/)|Registered fixed candidate checks and their executor|
|[graph](../../src/ergora/graph/)|Ready-node window, tool lifecycle, bounded LoopNode, STOP, original decisions and receipts|
|[improvement](../../src/ergora/improvement/)|Memory, evaluation, retrospective candidates and research|
|[interfaces](../../src/ergora/interfaces/)|CLI parser, HTTP routes, TUI and transport-specific presentation|
|[issues](../../src/ergora/issues/)|Tracker observations, issue snapshots and candidate writeback intents|
|[operations](../../src/ergora/operations/)|Backup, service control and tool diagnostics|
|[runtime](../../src/ergora/runtime/)|Process supervision, budget clocks, GPU leases and local/k8s JobRunner implementations|
|[storage](../../src/ergora/storage/)|Atomic file and SQLite state, locking and content identity|

## Graph execution

`graph.kernel.RoundPlan` validates the frozen dependency graph, including nested workflow entry and completion. It resolves leaf dependencies, blocked outputs and the scope of a revision. `RoundFrame` binds ports and tracks completed, waiting and active nodes. `run_round` fills available slots in manifest order, checks STOP between submissions and drains both worker pools before returning.

`agents.graphs` verifies standalone reservations and reconstructs original port values during recovery. `autopilot._scheduler` persists attempts, checks operator gates and owns workspace locks. Both supply reservation, dispatch, settlement and control callbacks. The coordinator has no dependency on either caller.

## Autopilot dispatch and evidence

Within `autopilot`, `_store` owns the fenced SQLite update. `_snapshots` freezes operator inputs, `_grants` verifies external artifacts and `_views` selects the resources each leaf can read. `_dispatch` recovers unsent attempts. For new work, `_staging` prepares the inputs, `_tickets` books the original grants and `_invocation` runs the backend outside the coordinator lock.

[Workspace capture](../../src/ergora/autopilot/workspace/capture.py) collects Git observations, dropped files and independent acceptance results. `workspace.seal` authenticates the receipt and report. `workspace.rollback` preserves the abandoned commit before reset. `storage.git` runs bounded Git commands and `storage.git_repository` resolves trusted executables and Git metadata.

`_preverify` checks original receipts before locked settlement. `_settlement` advances trials and `_decisions` applies operator choices. `_completion` verifies the final decision for observers and handoff readers. [Handoff verification](../../src/ergora/autopilot/_handoff_receipts.py) binds the original producers to the accepted manifest and the selected attempts.

## Durable external operations

`storage.state.State` opens SQLite in WAL mode with `synchronous=FULL`, foreign keys and explicit transactions. `autopilot.external_ops` uses the existing STRICT `external_operations` table. A short `BEGIN IMMEDIATE` transaction commits the run, leaf, attempt, unique operation key, request digest, provider, process identity (PID, start time and boot ID) and fencing epoch. The initial state is `waiting_external` with a null handle. A second transaction binds the returned handle and sets `running_external`. Provider calls occur outside both transactions.

The run keeps its in-flight reservation during WAITING_EXTERNAL. Each operation update compares the previous state and epoch, then increases the epoch. Recovery uses bounded `lookup(operation_key)` only when the handle is missing. Observation commits a terminal state and result together. The graph still verifies original Job receipts, artifacts and GPU release. Operator decisions and their audit events commit together. [Resolve an uncertain submission](../operations/autopilot.md#detached-jobs-and-recovery)

## Data and dependency boundaries

`data/` contains package resources. These include seven presets and the shared Skill library in `data/presets/skills/`. The top-level package graph is acyclic. Both `storage` and `runtime` have zero outgoing package dependencies. [Component change protocols](component-change-protocols.md) · [Auto-generated Code Map](CODE_MAP.md)

Import `JobSpec`, `JobHandle`, `JobObservation`, `JobArtifacts`, `JobState`, `JobRunner` and `get_job_runner` from `ergora.runtime.jobs`. Selecting `local` or `k8s` loads the corresponding provider on demand.

`agents.review_requests` binds source packets to Agent Runs. `evidence.agent_sources` reads their artifacts. `definitions.agents` owns result validation. Autopilot verifies Agent receipts in `autopilot._agent_receipts` and scores Job evidence in `autopilot.benchmark`.

[agents/flow_map.py](../../src/ergora/agents/flow_map.py) resolves the original FlowMap producer and validates its source and baseline digests. [agents/workflow_tools.py](../../src/ergora/agents/workflow_tools.py) binds each installed tool to an explicitly granted capability and a unique selected root request before dispatch. [execution/process_monitor.py](../../src/ergora/execution/process_monitor.py) monitors the fixed-check process and its descendants.
