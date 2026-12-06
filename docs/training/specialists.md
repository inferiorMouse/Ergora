# Select an optimization specialist

English · [简体中文](../zh-CN/training/specialists.md) · [Documentation](../README.md)

## General performance diagnosis

Install `training-optimization-specialists`. Run `ergora workflow presets` to check the exact root and its nineteen canonical directions under `coverage`.

```bash
ergora workflow install-preset training-optimization-specialists
ergora workflow show ergora-training-specialist-proposal 1.0.5 --material
```

The runtime probe reads actual configuration and original reports to identify the effective execution path and evidence gaps. Supply a reproducible symptom, entry point, fixed workload, hardware and the original sampling window. Keep gaps `unknown` and request bounded measurements from the original runner.

## Independent optimization-direction subtemplates

Four domain groups run in parallel after `root/probe/inventory`. `root/design/synthesize` synthesizes their originals and `root/measurement/review` independently reviews proposal readiness or actual measurements.

| Leaf | Canonical directions |
|---|---|
| `root/probe/inventory` | profiling, performance-diagnosis, memory-snapshot, sequence-packing |
| `root/specialists/kernels-compile` | cuda-graphs, low-precision, kernel |
| `root/specialists/moe-comm` | tp-dp-overlap, moe-dispatcher, moe-overlap |
| `root/specialists/parallel-memory` | memory-tuning, activation-recompute, cpu-offloading, parallelism, megatron-fsdp, hierarchical-cp |
| `root/specialists/pipeline-schedule` | recipe-model |
| `root/measurement/review` | model-verification, cluster-resiliency |

Select domain groups using the current profile, source map and correctness evidence. For example, set `specialist_groups: [moe-comm]` in [Autopilot](../operations/autopilot.md) to keep the MoE communication group alongside the runtime probe, synthesis and measurement review. Omit that field for the full seven leaves. Actual experiments require original runner authorization, budget, STOP ownership and paired evidence.
