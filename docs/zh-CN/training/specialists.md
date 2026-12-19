# 选择优化专家

[English](../../training/specialists.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 按访问范围和证据选择

| 需求 | 预设 | 各节点能看到什么 |
|---|---|---|
| 与实测的当前最佳版本比较 | `training-optimization-loop` | `root/execute` 在授权工作树中实验并读取已有测量。`root/review` 独立检查捕获的候选。 |
| 排除历史试验对提案的影响 | `training-optimization-fork` | `root/propose` 只读问题简报，无法查看工作区、试验历史和共享案例。`root/calibrate` 管理测量与试验预算。`root/review` 审查候选。 |
| 只解释已有证据，无需编辑或运行负载 | `evidence-report` | 为 `root/author` 提供原始材料并选择 `--leaf-skill root/author=ergora-optimization-report`。[报告边界](../review/evidence-reports.md) |

既有尝试可能影响提案时，考虑盲提案分支。若下一步决策依赖现场查阅源码或测量结果，使用常规循环。若实验由外部负责人执行，[交接已审查的提案](proposals.md)。

## 准备对比

[启动试验](../operations/autopilot.md#优化试验)前，固定干净的工作树、负载、基线、质量条件、预算和停止规则。两个优化预设的执行节点都带有 `ergora-training-flow-map`，可用于追踪依赖与状态生命周期。

内存压力需比较各秩活跃分配、预留内存与峰值。吞吐偏低时区分输入等待、通信与计算。在计时窗口之外采集剖析数据。归因前检查数值一致性与重启行为。[限制轮次与作业](controllers.md)
