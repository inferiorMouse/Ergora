# Prepare and hand off a specialist proposal

English · [简体中文](../zh-CN/training/proposals.md) · [Documentation](../README.md)

Use this guide when an external experiment owner needs a formal proposal. For a workspace experiment, [choose the loop or blind fork](specialists.md) first. Their built-in leaves do not require the external specialist template described below.

## Hand off a reviewed proposal

Preserve the frozen manifest, leaf inputs, original results and actual backend records. Name the candidate commit, baseline commit, workload, correctness criteria, resource budget and stop conditions. Export the accepted proposal as a `training-experiment` handoff. To measure it, select the benchmark Job request and authorize its tool in the target environment. Inspect paired samples and required quality checks before the project owner decides on adoption. [Autopilot handoffs and benchmark Jobs](../operations/autopilot.md)

## Memory, Skills and sources

- Save verified project conventions as memory with provenance and revisions. `ergora workflow plumbing agent run PROJECT planner --prompt FILE --recall QUERY` passes selected project memories as checkable observations.
- Save operational knowledge in standard Skill directories. Evaluate candidate Skills on fixed train / validation / holdout splits, checking correctness, reported costs and generalization limits before explicit adoption. This optimizes text assets, without updating model weights.
- Configure bounded URL observations for explicit official documentation/paper sources. Changes generate proposals awaiting review.

For JSON inputs/outputs and adoption, use [Skill evaluation](../improvement/skills-and-evaluation.md), [memory](../improvement/memory.md) and [source research](../improvement/research.md). Base [installation](../install/linux.md), [console operation](../operations/console.md) and [backup](../operations/backup-recovery.md) have separate owners.

## Integrating specialized Agents

Templates declare experiment-planner, performance-analyst and kernel-tuner capabilities/artifacts in `agent-contract.json`; project-role bindings select actual Agents. Project runners can connect parameter searches to existing tools such as Optuna. Trusted experiment execution and numerical/quality/performance revalidation stay outside the generator.

Keep generator reports with the candidate. Verify its correctness and performance on the selected workload. [Backend guide](../agents/backends.md)

## Optional experiment-expert proposals

Use the optimization loop to test a falsifiable proposal. Record the effective runtime settings and evidence gaps first.

For each intervention, record its source or measurement evidence, invariants, budget, stop conditions and rollback procedure. Mark missing measurements explicitly.

## Source-anchored flow maps

```bash
ergora run start autopilot.yaml --workspace-dir "$WORKTREE"
```

Select `training-optimization-loop` in the profile. The executor traces algorithm, dependencies and state lifetimes. A formal map port still requires both original digests.

## Organize complete proposals around bottlenecks

Supply the request, original source, effective configuration and comparable baseline. Use matched unprofiled timings and independent quality evidence for claims.

## When to refresh measurements and profiles

|Evidence artifact|When to capture or refresh|
|---|---|
|Paired baseline/candidate measurements|Every round: record unprofiled whole-step latency, throughput, memory and required correctness/quality checks before adoption.|
|NSYS / NCU profiles|Capture a trusted baseline on round 1. Recapture selectively in later rounds when parallelism topology, input shapes, or execution paths change, bottleneck rankings may shift, or existing evidence cannot explain an observed delta.|
|Source-anchored FlowMap|Map the primary path on round 1. For same-callsite implementation changes, update only affected sections; redraw impacted regions when communication paths, recomputation, or tensor lifetimes change.|

Use the original baseline and candidate Job receipts to compare paired observations. Record the workload, environment, raw samples and quality checks alongside the proposal. [Bounded rounds](controllers.md) · [Specialist selection](specialists.md)
