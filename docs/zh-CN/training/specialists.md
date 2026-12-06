# 选择优化专家

[English](../../training/specialists.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 通用性能诊断

安装 `training-optimization-specialists`，在 `ergora workflow presets` 输出的 `coverage` 中核对当前根与十九个规范方向。

```bash
ergora workflow install-preset training-optimization-specialists
ergora workflow show ergora-training-specialist-proposal 1.0.5 --material
```

运行时探针读取实际配置和原报告，定位有效运行路径并记录缺失证据。为诊断准备可复现症状的反馈命令、实际入口、固定工作负载、硬件和原采样窗口。缺少可比报告时保留 `unknown`，由原运行方补充有界测量。

## 独立优化方向子模板

`root/probe/inventory` 之后运行四个并行领域组。`root/design/synthesize` 综合原结果，`root/measurement/review` 独立核对提案或实际测量证据。

|叶节点|方向|
|---|---|
| `root/probe/inventory` | `profiling`、`performance-diagnosis`、`memory-snapshot`、`sequence-packing` |
| `root/specialists/kernels-compile` | `cuda-graphs`、`low-precision`、`kernel` |
| `root/specialists/moe-comm` | `tp-dp-overlap`、`moe-dispatcher`、`moe-overlap` |
| `root/specialists/parallel-memory` | `memory-tuning`、`activation-recompute`、`cpu-offloading`、`parallelism`、`megatron-fsdp`、`hierarchical-cp` |
| `root/specialists/pipeline-schedule` | `recipe-model` |
| `root/measurement/review` | `model-verification`、`cluster-resiliency` |

按当前 profile、源码流图和正确性证据选择领域。在 [Autopilot](../operations/autopilot.md) 配置 `specialist_groups: [moe-comm]` 可将四个领域组收窄为 MoE 通信组，依然保留探针、综合与测量审查。未设置该字段时运行完整七叶图。正式实验由原运行方在批准后执行，保留原始身份、预算、停止及配对证据。
