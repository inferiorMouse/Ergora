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

安装 `training-optimization-specialists` 可运行只读的七叶四级提案图。运行时探针后并行筛选四个领域，随后进行跨域综合与独立测量审查。见[领域及叶节点](specialists.md)。设计专家 `ergora-experiment-designer@2.1.7` 与测量审查者 `ergora-measurement-reviewer@2.0.8` 保留定义中的实际后端与强度要求。

为每项改动记录源码或测量依据、不变量、预算、停止条件和回退步骤。明确标出缺失的测量。

## 源码锚定流图

```bash
ergora workflow install-preset training-flow-map
ergora workflow show ergora-training-flow-map 1.1.4 --material
```

该根提供独立只读叶节点 `root/map`，绑定 Agent `ergora-training-flow-analyst@1.1.3`。请通过[完整清单与单叶输入](../definitions/workflows/leaf-calls.md#准备完整的单叶输入)为根 `ergora-training-flow-map@1.1.4` 生成授权文件和清单，并提供完整训练入口、调用方、实际配置、要求及已有原报告。来自[精确本地材料包](../review/materials.md)的完整 `review read` 结果也可作为任务输入。该 Skill 自包含且无外部附件，支持已认证后端的 `text-only` 模式。

```bash
ergora workflow prepare-from-manifest ./flow-map-manifest root/map \
  --task ./full-training-source.json --directory ./flow-map-input --max-prompt-bytes 1000000
ergora workflow run-input my-project ./flow-map-input --backend codex \
  --mode text-only --timeout 600
```

原运行响应保留三份产物：源码锚定算法流图、执行/通信/并行依赖图以及关键状态生命周期表，同时给出必要依赖、可证伪的去冗余假设和最小补充证据请求。它严格区分已读源码、推断、配置声明与实际运行时；缺失外部模块或 trace 会显式将流图标为不完整。对于相同代码、数学零项或重复存储，移除前必须核查生产者/消费者、梯度与集合通信、版本与生命周期，不能仅凭表象判断。

先保留原参考与工作负载/语义，再由原 runner 固定可比基线和测量。流图本身不证明瓶颈、已实现并行度或性能收益。请显式将该叶节点的完整原结果交给设计与诊断专家；它绝不会自动调用后续节点。算子专家评估保留在下方新的整体路径中，并可得出无需算子改动的结论。应依据证据选择实际的解耦/去冗余、显存、通信、主机调度或算子干预。多轮执行归原 owner 负责；该叶节点既不替代训练，也不替代采用批准。

## 围绕瓶颈组织完整提案

在 `proposal-inputs.json` 的根 `task` 对象内提供完整需求、原始源码、实际配置和可比基线。按[完整清单流程](../definitions/workflows/compose.md#保存和分享完整组合)准备只读授权，使用清单回执中的摘要。

```bash
ergora workflow install-preset training-optimization-specialists
ergora workflow prepare-manifest ergora-training-specialist-proposal 1.0.6 \
  --grant ./proposal-grant.json --directory ./proposal-manifest
ergora workflow run PROJECT ./proposal-manifest --manifest-digest MANIFEST_SHA256 \
  --inputs ./proposal-inputs.json --directory ./original-proposal-run \
  --max-prompt-bytes 500000 --timeout 600 --recoverable
```

图按端口传递并核验原结果。使用 `ergora run graph inspect` 观察原图运行。单独调用某一叶节点时，请提供该叶所需的所有原始上游结果及其身份。测量审查区分提案准备度和实测采用条件，保留不增益、噪音、失败及未知情况。

## 何时更新测量与剖析数据

| 证据产物 | 采集或刷新时机 |
| --- | --- |
| 基线与候选的配对测量 | 每轮必做：记录无 profiler 干扰的整步耗时、吞吐、显存及必需的正确性/质量门禁，再决定是否采用。 |
| NSYS / NCU 剖析 | 首轮采一次可信基线；后续仅在并行拓扑、输入形状或执行路径变化、瓶颈排序可能改变，或已有证据无法解释实测差异时，在显式预算下定向补采。 |
| 源码锚定 FlowMap | 首轮画清主路径；若仅是同一调用点的实现变更，只更新受影响段落；改了通信路径、重计算或张量生命周期时，再重画受影响部分。 |

根据原始基线与候选作业回执比较配对观测，并随提案保存负载、环境、原始样本和质量检查。[有界轮次](controllers.md) · [专家选择](specialists.md)
