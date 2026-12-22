# Ergora 文档

[English](README.md) · 简体中文 · [项目 README](../README.zh-CN.md)

**[首次验证工作流输入](zh-CN/getting-started.md)** 从临时 Git 项目开始。冻结内置 `evidence-report` 工作流，为 `root/author` 装配合成源码，离线检查准入。实际生成报告需要通过后端认证。

## 快速上手

[安装 Linux 或 WSL2 版本](zh-CN/install/linux.md) · [安装 Windows 版本](zh-CN/install/windows.md) · [配置 Agent](zh-CN/agents/configuration.md) · [登记项目](zh-CN/projects/registration.md)

## 核心概念

- [项目与工作区](zh-CN/concepts/projects-and-workspaces.md)说明代码、状态和执行记录的存放位置。
- [Agent 与资源](zh-CN/concepts/agents-and-resources.md)和[组合与清单](zh-CN/concepts/compositions-and-manifests.md)说明工作流冻结哪些内容。
- [权限与授权](zh-CN/concepts/permissions-and-grants.md)和[提案、执行与门禁](zh-CN/concepts/proposals-execution-and-gates.md)区分提案与执行许可。
- [目标模式与恢复](zh-CN/concepts/goal-mode-and-recovery.md)说明中断后哪些约束继续生效。

## 任务指南

先[选择工作流](zh-CN/operations/best-practices.md)，或直接进入当前步骤。

| 目标 | 从哪里开始 | 接下来核对什么 |
|---|---|---|
| 审查变更 | [固定审查材料](zh-CN/review/materials.md) | [调用审查者并汇总结果](zh-CN/review/invoke-and-aggregate.md) · [训练审查](zh-CN/review/training.md) |
| 解释原始证据 | [撰写报告](zh-CN/review/evidence-reports.md) | [读取回执](zh-CN/reference/contracts.md) |
| 优化训练 | [选择专家](zh-CN/training/specialists.md) | [交接提案](zh-CN/training/proposals.md) · [限制轮次与作业](zh-CN/training/controllers.md) |
| 验证候选 | [执行已登记的检查](zh-CN/development/run-and-recover.md) | [离线验证交接包](zh-CN/development/evidence-and-export.md) |
| 只读访问工单与 PR/MR | [配置 tracker 与 `ops github`](zh-CN/projects/issues.md) | [采集 PR/MR 审查材料](zh-CN/review/materials.md) |
| 构建工作流 | [定义 Agent](zh-CN/definitions/agents.md) · [管理资源](zh-CN/definitions/resources.md) | [组合与冻结](zh-CN/definitions/workflows/compose.md) · [调用单叶](zh-CN/definitions/workflows/leaf-calls.md) |
| 修改定义 | [检查端口与路由](zh-CN/definitions/workflows/contracts.md) | [审核授权](zh-CN/definitions/workflows/permissions.md) · [发布修订](zh-CN/definitions/workflows/revisions.md) |
| 从已完成的运行中学习 | [选择改进方向](zh-CN/improvement/workflow.md) | [回放验证假设](zh-CN/improvement/retrospectives.md) · [评测 Skill](zh-CN/improvement/skills-and-evaluation.md) |
| 保留有用知识 | [记录项目记忆](zh-CN/improvement/memory.md) | [审查来源变更](zh-CN/improvement/research.md) |

## 运维

[控制和恢复 Autopilot 运行](zh-CN/operations/autopilot.md) · [使用控制台](zh-CN/operations/console.md) · [使用终端](zh-CN/operations/tui-and-themes.md) · [备份与恢复](zh-CN/operations/backup-recovery.md) · [升级](zh-CN/install/upgrades.md) · [排查故障](zh-CN/reference/troubleshooting.md)

## 参考

查阅 [CLI 命令](zh-CN/reference/cli.md)、[契约与回执](zh-CN/reference/contracts.md)、[Agent 后端](zh-CN/agents/backends.md)或[术语表](zh-CN/GLOSSARY.md)。如果你在设计自己的编码 Agent 环境，[Agent 外围环境与 Skill 精简](zh-CN/operations/agent-environment-reference.md)提供一次性能力探测和可移植 Skill 的设计示例。

## 设计与理念

从[设计概览](zh-CN/design/overview.md)了解[存储](zh-CN/design/storage-and-identity.md)、[组合](zh-CN/design/composition-and-definitions.md)、[协同与并行](zh-CN/design/coordination-and-parallelism.md)、[执行](zh-CN/design/execution-and-data-plane.md)、[证据](zh-CN/design/authority-evidence-and-handoff.md)和[治理](zh-CN/design/interfaces-governance-and-rsi.md)背后的取舍。

## 工程演进纪事

首篇是[从编排到信任](zh-CN/chronicles/01-trusted-core.md)。八篇现场复盘记录了影响设计决策的实验、失败和转折。

## 架构与决策

先在[框架导览](zh-CN/architecture/framework-tour.md)中追踪一次运行，再查找[模块职责](zh-CN/architecture/module-map.md)、[接口](zh-CN/architecture/interfaces.md)与[变更协议](zh-CN/architecture/component-change-protocols.md)。阅读[历史决策](zh-CN/architecture/decisions/)时，对照[当前架构](zh-CN/architecture/current.md)和[实施计划](zh-CN/PLAN.md)。

[格式](zh-CN/architecture/contracts/formats.md) · [标识](zh-CN/architecture/contracts/identities.md) · [状态迁移](zh-CN/architecture/state-migrations.md) · [测试](zh-CN/architecture/testing.md) · [协作约定](../AGENTS.md) · [第三方声明](../THIRD_PARTY_NOTICES.md)
