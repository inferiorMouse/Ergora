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

## Data and dependency boundaries

`data/` contains package resources. These include seven presets and the shared Skill library in `data/presets/skills/`. The top-level package graph is acyclic. Both `storage` and `runtime` have zero outgoing package dependencies. [Component change protocols](component-change-protocols.md) · [Auto-generated Code Map](CODE_MAP.md)

Import `JobSpec`, `JobHandle`, `JobObservation`, `JobArtifacts`, `JobState`, `JobRunner` and `get_job_runner` from `ergora.runtime.jobs`. Selecting `local` or `k8s` loads the corresponding provider on demand.

`agents.review_requests` binds source packets to Agent Runs. `evidence.agent_sources` reads their artifacts. `definitions.agents` owns result validation. Autopilot verifies Agent receipts in `autopilot._agent_receipts` and scores Job evidence in `autopilot.benchmark`.

[agents/flow_map.py](../../src/ergora/agents/flow_map.py) resolves the original FlowMap producer and validates its source and baseline digests. [agents/workflow_tools.py](../../src/ergora/agents/workflow_tools.py) binds each installed tool to an explicitly granted capability and a unique selected root request before dispatch. [execution/process_monitor.py](../../src/ergora/execution/process_monitor.py) monitors the fixed-check process and its descendants.
