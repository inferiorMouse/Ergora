# Current architecture and supported scope

English · [简体中文](../zh-CN/architecture/current.md) · [Documentation](../README.md)

Ergora compiles immutable Agent and Workflow definitions under a project grant. The wheel ships workflow presets plus a shared Skill library under `src/ergora/data/presets/skills/`. Operators can install a preset, inspect its expanded leaves and permissions, then freeze the accepted preview. [Composition guide](../definitions/workflows/compose.md)

## Execution and observation

Single-shot graphs and checkpointed Autopilot runs share the ready-node window in `graph/kernel.py`. Each caller owns its reservations, grant, clock and receipts. A bounded `LoopNode` can repeat an acyclic body, compare a finite metric with a target, or stop at a STOP fence or round limit. Temporal workflows can wait or continue as new from a saved boundary. [Graph decisions](../improvement/campaigns.md)

Each permitted Job node uses the `local` or `k8s` provider. The benchmark reader validates the original Job output, candidate selection, measurement window and quality result before scoring the round. [Benchmark Jobs](../operations/autopilot.md)

New runs freeze `RENDER_POLICY_V3` so sibling prompts can reuse their common prefix in a provider KV cache. The per-attempt `resource_meter` records elapsed time, compiled prompt size, remaining prompt capacity and round index. Provider hit rates require provider measurements. [Prompt measurements](../delivery/autopilot-prompts.md)

## Release, CI and governance gates

The source has 14 top-level Python packages plus packaged data. The package graph is acyclic. The static checks, installed-wheel qualification, live Temporal job and bilingual site build have separate evidence. [Module map](module-map.md) · [Testing](testing.md)

## Candidate checks and review

Standalone review prepares material for exact commits. A registered fixed check requires the original export, verification configuration, packet and manifest. Use the original operation ID after an uncertain response. [Candidate checks](../development/run-and-recover.md)
