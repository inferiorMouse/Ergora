# Prepare and hand off a specialist proposal

English · [简体中文](../zh-CN/training/proposals.md) · [Documentation](../README.md)

## Hand off a reviewed proposal

Preserve the frozen manifest, leaf inputs, original results and actual backend records. Name the candidate commit, baseline commit, workload, correctness criteria, resource budget and stop conditions. Export the accepted proposal as a `training-experiment` handoff. To measure it, select the benchmark Job request and authorize its tool in the target environment. Inspect paired samples and required quality checks before the project owner decides on adoption. [Autopilot handoffs and benchmark Jobs](../operations/autopilot.md)

## Memory, Skills and sources

- Save verified project conventions as memory with provenance and revisions. `ergora run agent run --recall QUERY` passes selected project memories as checkable observations.
- Save operational knowledge in standard Skill directories. Evaluate candidate Skills on fixed train / validation / holdout splits, checking correctness, reported costs and generalization limits before explicit adoption. This optimizes text assets, without updating model weights.
- Configure bounded URL observations for explicit official documentation/paper sources. Changes generate proposals awaiting review.

For JSON inputs/outputs and adoption, use [Skill evaluation](../improvement/skills-and-evaluation.md), [memory/ReMe](../improvement/memory.md) and [source research](../improvement/research.md). Base [installation](../install/linux.md), [console operation](../operations/console.md) and [backup](../operations/backup-recovery.md) have separate owners.

## Integrating specialized Agents

Templates declare experiment-planner, performance-analyst and kernel-tuner capabilities/artifacts in `agent-contract.json`; project-role bindings select actual Agents. Project runners can connect parameter searches to existing tools such as Optuna. Trusted experiment execution and numerical/quality/performance revalidation stay outside the generator.

Use the CLI to prepare or run a native ForgeKernel candidate. Inspect its record on the project tools page. [ForgeKernel](../agents/forgekernel.md)

Keep generator reports with the candidate. Verify its correctness and performance on the selected workload. [Backend guide](../agents/backends.md)

## Optional experiment-expert proposals

Install `training-optimization-specialists` for the seven-leaf, four-stage read-only proposal graph. The runtime probe precedes parallel screening in four domains, cross-domain synthesis, and independent measurement review. See [domain ownership and leaf paths](specialists.md). The design and review leaves select the backends and effort declared by `ergora-experiment-designer@2.1.7` and `ergora-measurement-reviewer@2.0.9`.

For each intervention, record its source or measurement evidence, invariants, budget, stop conditions and rollback procedure. Mark missing measurements explicitly.

## Source-anchored flow maps

```bash
ergora workflow install-preset training-flow-map
ergora workflow show ergora-training-flow-map 1.1.4 --material
```

This root provides independent read-only leaf `root/map`, with Agent `ergora-training-flow-analyst@1.1.3`. Generate grant/manifest for root `ergora-training-flow-map@1.1.4` through [complete manifest and single-leaf input](../definitions/workflows/leaf-calls.md#prepare-complete-single-leaf-input), supplying complete training entry points, callers, actual configuration, requirements and existing original reports. Complete `review read` results from an [exact local package](../review/materials.md) can also serve as task. The Skill is self-contained without external attachments and supports authenticated backends' `text-only` mode.

```bash
ergora workflow prepare-from-manifest ./flow-map-manifest root/map \
  --task ./full-training-source.json --directory ./flow-map-input --max-prompt-bytes 1000000
ergora workflow run-input my-project ./flow-map-input --backend codex \
  --mode text-only --timeout 600
```

The original run response retains three artifacts: source-anchored algorithm map, execution/communication/parallel-dependency map, and key-state lifecycle table. It also supplies necessary dependencies, falsifiable redundancy-removal hypotheses and minimal additional-evidence requests. It distinguishes read source, inference, configuration declarations and actual runtime; missing external modules/traces explicitly make maps incomplete. Identical code, mathematical zero terms or repeated storage require checking producers/consumers, gradients/collectives, versions and lifecycles before removal; appearance alone is insufficient.

Preserve original reference and workload/semantics first; the original runner then fixes comparable baseline and measurements. Maps themselves prove no bottleneck, implemented parallelism or gain. Explicitly hand this leaf's complete original result to design/diagnosis experts; it never automatically invokes later nodes. Kernel-expert assessment remains in the new overall path below and may conclude no kernel change is needed. Select actual decoupling/redundancy, memory, communication, host-scheduling or operator interventions by evidence. Original owners retain multi-round execution; this leaf replaces neither training nor adoption approval.

## Organize complete proposals around bottlenecks

In `proposal-inputs.json`, put the complete request, original source, effective configuration and comparable baseline in the root `task` object. Prepare a read-only grant through the [complete manifest procedure](../definitions/workflows/compose.md#save-and-share-a-complete-composition) and use the returned manifest digest.

```bash
ergora workflow install-preset training-optimization-specialists
ergora workflow prepare-manifest ergora-training-specialist-proposal 1.0.7 \
  --grant ./proposal-grant.json --directory ./proposal-manifest
ergora workflow run PROJECT ./proposal-manifest --manifest-digest MANIFEST_SHA256 \
  --inputs ./proposal-inputs.json --directory ./original-proposal-run \
  --max-prompt-bytes 500000 --timeout 600 --recoverable
```

The graph passes complete original results through its declared ports. Read the original run with `ergora run graph inspect`. For an explicit single-leaf call, supply the complete predecessor results and their identities yourself. Measurement review distinguishes proposal readiness from measured adoption and retains no-gain, noise, failed and unknown outcomes.

## When to refresh measurements and profiles

|Evidence artifact|When to capture or refresh|
|---|---|
|Paired baseline/candidate measurements|Every round: record unprofiled whole-step latency, throughput, memory and required correctness/quality checks before adoption.|
|NSYS / NCU profiles|Capture a trusted baseline on round 1. Recapture selectively in later rounds when parallelism topology, input shapes, or execution paths change, bottleneck rankings may shift, or existing evidence cannot explain an observed delta.|
|Source-anchored FlowMap|Map the primary path on round 1. For same-callsite implementation changes, update only affected sections; redraw impacted regions when communication paths, recomputation, or tensor lifetimes change.|

Use the original baseline and candidate Job receipts to compare paired observations. Record the workload, environment, raw samples and quality checks alongside the proposal. [Bounded rounds](controllers.md) · [Specialist selection](specialists.md)
