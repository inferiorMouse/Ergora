# 4. Two coordination modes, rotation and parallelism

English · [简体中文](../zh-CN/design/coordination-and-parallelism.md) · [Documentation](../README.md) · [Design overview](overview.md)

A reviewer should be able to reach a different conclusion from the author. An engineer tuning a slow step needs to remember which trace led to the last edit. Sending both people the same complete conversation serves neither purpose well.

[ADR 0011](../architecture/decisions/0011-two-mode-coordination-and-harness-principles.md) keeps **one trusted core and two coordination modes**. Both depend on the same candidate identity, permission checks, durable attempts, time limits and independent acceptance. What changes is who directs the next step and which observations should travel with it.

## Mode A protects independent judgment

The host orders the graph, freezes the premise and limits each leaf to its assigned view. In blind verification, author commentary and peer verdicts would give the reviewer a conclusion before the evidence. The host filters those inputs before exposing indexes or grants. A normal follow-up with prior objections has a different purpose. Use it to verify remediation and keep it separate from a fresh blind judgment.

In the optional design council, two read-only critics use different model families. The host compares `common_premise_digest` **after** fitting the brief, accounting for repository identity, authorized inventory, grants and neutral cards. It keeps proposals separate until sealed. A later exchange can target a disputed claim without rewriting either opening. Equal premises make disagreement interpretable. They cannot compensate for a missing file in both views.

## Mode B keeps the probe next to the edit

The [optimization workflow](../../src/ergora/data/presets/workflows/ergora-training-optimization-loop/workflow.json) pairs an executor with a required reviewer. A sprint can contain several local probes, edits and reversions. A costly trial gets its own reservation and receipt. The model session, trial and review therefore have different lifetimes.

```mermaid
flowchart TD
  A["Mode B · Explore"] --> B["Freeze candidate"]
  B --> C["Independent measurement"]
  C -->|Eligible gain| D["Mode A · Blind review"]
  C -->|Valid challenge| E["Operator decision"]
```

The diagram shows two reasons to interrupt exploration. A supported `assumption_challenge` holds the exact candidate for [human adjudication](authority-evidence-and-handoff.md). Neither the actor nor the reviewer can rewrite the score. Final delivery also requires review. The [milestone exception](../../src/ergora/autopilot/policy/trial_custody.py) covers only an admitted exploration trial ending on the unchanged incumbent with a clean workspace, no held challenge, no pending reconciliation and no final delivery.

A separate planner may be useful when it can settle a real dependency. In a December 2026 training experiment, both two-leaf arms reached execution and independent review. Neither three-leaf arm did so end to end. One planner produced malformed output and another run failed at external handoff. There was one observation per cell across different releases and one extension. Retest with faster, stronger planners and new clients. Separate output reliability and latency from the question of what a planner can learn without running a probe.

## Decide what can run in parallel

| Relationship | Design choice | Example |
|---|---|---|
| 1. Must be serial | Freeze the upstream result before crossing a causal or permission boundary. | Edit, capture, then verify. |
| 2. Prefer serial | Keep rapidly changing local knowledge with one actor. | Profile, adjust and probe again. |
| 3. Either can work | Compare startup and synthesis time with useful work. | One review packet or several medium-sized topics. |
| 4. Prefer parallel | Give peers disjoint ownership and an inexpensive way to combine results. | Independent subsystem changes with a shared integration check. |
| 5. Preserve independence | Seal judgments before comparison, even if capacity forces separate time slots. | Blind critics evaluating the same design. |

For a split review, keep production code and its tests together, give each shared boundary an owner and reserve time to examine interactions. The slowest branch and the final synthesis determine when a complete answer can arrive.

**One December 2026 comparison** froze a 59-file distributed-training PR. Full review gave specialists the whole packet. Slicing divided the packet and added an audit. Recall counts distinct known high-priority runtime causes, excluding test-only defects.

| Delivered review | P1 causes found | MCP attempts | Elapsed seconds |
|---|---:|---:|---:|
| Full | 7/10 | 791 | 1,156.4 |
| Sliced | 4/10 | 1,106 | 1,156.8 |

All 30 production files landed in one slice. Only two of five leaves returned results by their deadlines, and the final audit timed out. Full was the better choice for this packet. Releases, clients, axes and deadlines differed. Calls cannot establish equal billing. Retest stronger reviewers on balanced multi-subsystem changes with matched budgets and independently adjudicated causes. Include a solo baseline and compare false positives, recall, latency and usage. This comparison never tested whether four specialists beat one agent.

## Route effort and spend quota deliberately

1. Use deterministic host code for diff preparation, schema checks and receipt verification. This costs **zero new inference tokens**. CPU time and later reading still cost resources.
2. For routine work, rotate among compatible routes measured to be fast or inexpensive for that task.
3. Reserve deep reasoning for ambiguity that could change the decision, such as whether a faster benchmark moved work outside the timed region.
4. For iterative discovery, budget a sustained sprint with time left for verification and cleanup. Mode B describes workspace continuity. The separate `persistent` reasoning setting requires an explicitly qualified Codex route. The bundled executor defaults to `high`.

The [writer reservation](../../src/ergora/autopilot/policy/profiles.py) makes that trade-off concrete. With 900 seconds remaining, a 900-second leaf limit, an uncapped downstream trial review and 15 seconds of inline acceptance, the model gets 345 seconds. Review reserves 450 seconds and capture and teardown reserve 90. A longer reasoning setting must still fit that window.

[Routing](../../src/ergora/configuration/routing.py) identifies the model family behind a client. On eligible follow-ups, [rotation](../../src/ergora/autopilot/inputs/_review_rotation.py) compares each axis's observed family to its default and looks for a compatible alternative when they match. Explicit route overrides take precedence. Automatic skips produce diagnostics. An impossible forced swap fails admission.

[Family checks](../../src/ergora/autopilot/inputs/_provenance.py) enforce diversity for councils and host-counterfactual writer/auditor pairs, including after an authorized fallback. Two client names can still access one family. Whether diversity improves recall is an empirical question. With each model or client upgrade, compare same-family and cross-family blind review at equal cost and remeasure effort against useful findings per second.

Quota exhaustion pauses work. Ordinary quota checkpoints allow retry or abort, with explicit authorization for a substitute route. The owner-clock path permits abort only. Switching routes cannot replenish the budget. [Routing tests](../../tests/test_autopilot_admission_and_routing.py) · [Review guide](../review/invoke-and-aggregate.md) · [Autopilot](../operations/autopilot.md)
