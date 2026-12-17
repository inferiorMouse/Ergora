# 选择优化专家

[English](../../training/specialists.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 通用性能诊断

使用 `training-optimization-loop` 规划、执行并审查有界实验。从实测瓶颈出发。内存压力需比较各秩活跃分配、预留内存与峰值。吞吐偏低时区分输入等待、通信与计算。归因前检查数值一致性与重启行为。

挂载 `--leaf-skill root/execute=ergora-training-flow-map` 分析源码与状态生命周期。只读工作使用 `evidence-report` 并挂载 `--leaf-skill root/author=ergora-optimization-report`。[迁移说明](../delivery/retired-presets.md)
