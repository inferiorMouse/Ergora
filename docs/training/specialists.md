# Select an optimization specialist

English · [简体中文](../zh-CN/training/specialists.md) · [Documentation](../README.md)

## General performance diagnosis

Use `training-optimization-loop` to plan, execute and review a bounded experiment. Start from the measured bottleneck. For memory pressure compare live allocations, reserved memory and peaks per rank. For low throughput separate input stalls, communication and compute. Check numerical parity and restart behavior before attributing gains.

Attach `--leaf-skill root/execute=ergora-training-flow-map` for source and state lifetime analysis. For read-only work use `evidence-report` with `--leaf-skill root/author=ergora-optimization-report`. [Migration](../delivery/retired-presets.md)
