# 准备并交接专家提案

[English](../../training/proposals.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 交接已审查的提案

保留冻结清单、叶节点输入、原始结果和实际后端记录。明确候选与基线提交、负载、正确性条件、资源预算和停止条件。将接受的提案导出为 `training-experiment` 交接包。测量时在目标环境中选择基准作业请求并授权相应工具。项目负责人依据配对样本与必需的质量检查决定是否采用。[自动驾驶交接与基准作业](../operations/autopilot.md)

## 记忆、Skill 与来源

- 将经核验的项目约定保存为带出处和修订号的记忆。`ergora run agent run --recall QUERY` 会把选中的项目记忆作为可核验观察传入。
- 将操作性知识保存在标准 Skill 目录中。导入候选后，须在固定的 `train / validation / holdout` 切分上评估正确性、报告成本与泛化边界，再显式采用。这只优化文本资产，不更新模型权重。
- 可为明确的官方文档或论文来源配置有界 URL 观察；内容变化会生成待审阅提案。

JSON 输入输出与采用流程见[Skill 评价](../improvement/skills-and-evaluation.md)、[记忆与 ReMe](../improvement/memory.md)以及[来源调研](../improvement/research.md)。基础[安装](../install/linux.md)、[控制台操作](../operations/console.md)与[备份恢复](../operations/backup-recovery.md)由各自独立指南负责。

## 集成专长 Agent

模板在 `agent-contract.json` 中声明 `experiment-planner`、`performance-analyst` 与 `kernel-tuner` 的能力与产物；由项目角色绑定选择实际 Agent。项目 runner 可将参数搜索对接到 Optuna 等既有工具。可信实验执行以及数值/质量/性能复验始终保留在生成器之外。

使用 CLI 准备或运行原生 ForgeKernel 候选，在项目工具页查看其记录。[ForgeKernel](../agents/forgekernel.md)

将生成器报告随候选保存，并在选定负载上核验正确性与性能。[后端指南](../agents/backends.md)

## 可选实验专家提案

使用优化闭环检验可证伪的提案。先记录实际运行设置和证据缺口。

为每项改动记录源码或测量依据、不变量、预算、停止条件和回退步骤。明确标出缺失的测量。

## 源码锚定流图

```bash
ergora workflow autopilot start autopilot.yaml --workspace-dir "$WORKTREE" --leaf-skill root/execute=ergora-training-flow-map
```

配置档选择 `training-optimization-loop`。执行节点追踪算法、依赖和状态生命周期。正式流图端口仍要求两个原始摘要。

## 围绕瓶颈组织完整提案

提供需求、原始源码、有效配置和可比基线。主张收益须给出匹配且无剖析开销的计时以及独立质量证据。

## 何时更新测量与剖析数据

| 证据产物 | 采集或刷新时机 |
| --- | --- |
| 基线与候选的配对测量 | 每轮必做：记录无 profiler 干扰的整步耗时、吞吐、显存及必需的正确性/质量门禁，再决定是否采用。 |
| NSYS / NCU 剖析 | 首轮采一次可信基线；后续仅在并行拓扑、输入形状或执行路径变化、瓶颈排序可能改变，或已有证据无法解释实测差异时，在显式预算下定向补采。 |
| 源码锚定 FlowMap | 首轮画清主路径；若仅是同一调用点的实现变更，只更新受影响段落；改了通信路径、重计算或张量生命周期时，再重画受影响部分。 |

根据原始基线与候选作业回执比较配对观测，并随提案保存负载、环境、原始样本和质量检查。[有界轮次](controllers.md) · [专家选择](specialists.md)
