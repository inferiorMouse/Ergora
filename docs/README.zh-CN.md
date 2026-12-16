# Ergora 文档

[English](README.md) · 简体中文 · [项目 README](../README.zh-CN.md)

按正在执行的任务选择指南。Ergora 提供完整的简体中文与英文文档。[当前计划](zh-CN/PLAN.md)区分已交付行为与等待实现或验收的工作。复现结果时应固定完整源码提交。

## 安装与运维

|任务|指南|
|---|---|
|安装 Ergora 并用现成优化模板完成首个引导任务|[新手入门](zh-CN/getting-started.md)|
|用简短配置档、可插拔节点检查点与模板监管者自动运行工作流|[配置化 Autopilot 与模板监管者](zh-CN/operations/autopilot.md)|
|选择预设、拆分大型变更并处理多轮审查异议|[最佳实践](zh-CN/operations/best-practices.md)|
|安装控制平面并准备离线 wheel|[Linux/WSL2](zh-CN/install/linux.md) · [Windows/PowerShell](zh-CN/install/windows.md)|
|配置后端登录、工具和有效 binding|[Agent 配置](zh-CN/agents/configuration.md)|
|登记仓库、tracker、角色和可信检查|[项目登记](zh-CN/projects/registration.md)|
|保留持久数据进行升级或重建|[升级](zh-CN/install/upgrades.md)|
|使用本地页面和编辑工作单元草稿|[控制台](zh-CN/operations/console.md)|
|诊断、启动、停止和恢复选定服务|[服务](zh-CN/operations/services.md)|
|建立协调一致的离线恢复点|[备份与恢复](zh-CN/operations/backup-recovery.md)|

安装不会认证 Agent、启动服务或授权任务。Control-home 备份不包含存储在其他位置的执行数据。

## 核心概念

在运行真实任务之前，先通过以下短页建立 Ergora 的核心心智模型。

|概念|指南|
|---|---|
|业务 Git 仓库、`$ERGORA_HOME`、外部 `STATE` 与候选分支边界|[项目与工作空间](zh-CN/concepts/projects-and-workspaces.md)|
|版本化专家 Agent、Skill、说明继承与模型后端绑定|[Agent 与共享资源](zh-CN/concepts/agents-and-resources.md)|
|嵌套工作流 DAG、结构继承、控制依赖、命名端口与冻结清单|[工作流组合与冻结清单](zh-CN/concepts/compositions-and-manifests.md)|
|`schema_version: 1` 权限授予、只窄化不放宽上限与静态预算|[权限边界与授予文件](zh-CN/concepts/permissions-and-grants.md)|
|提案交接、作业授权与候选验收|[提案、执行与证据门禁](zh-CN/concepts/proposals-execution-and-gates.md)|
|两步锁定契约、Goal Mode 诚实边界、原身份恢复与离线备份|[目标模式与故障恢复](zh-CN/concepts/goal-mode-and-recovery.md)|

## 设计原理

从小到大循序渐进地阅读以下六章，彻底理解 Ergora 的分层哲学、接口设计逻辑、代码组织方式与刻意的边界取舍。

|层次|指南|
|---|---|
|第一性原理、六层纵深架构，以及为什么刻意拒绝某些看似方便的功能|[设计哲学与第一性原理](zh-CN/design/overview.md)|
|原子落盘、SHA-256 内容身份、单调时钟、GPU 租约与 Landlock 安全原语|[最底层：存储、标识与安全原语](zh-CN/design/storage-and-identity.md)|
|不可变 Skill、Agent、嵌套工作流、授权与冻结清单|[模块化组合：从原语到冻结清单](zh-CN/design/composition-and-definitions.md)|
|就绪节点调度、作业句柄、提示词字节测量与有界轮次|[执行层、只读协议与持久长循环](zh-CN/design/execution-and-data-plane.md)|
|权威 Owner Receipts、独立审查门禁、证据交接包与崩溃恢复机制|[权威性、证据链与崩溃恢复](zh-CN/design/authority-evidence-and-handoff.md)|
|14 个子包、无环依赖与改进的显式采纳|[代码组织、自动治理与递归自我改进](zh-CN/design/interfaces-governance-and-rsi.md)|

## 审查已有候选

依据确切提交准备[审查材料](zh-CN/review/materials.md)。对于已登记的导出，可[授权固定检查](zh-CN/development/run-and-recover.md)并读取原作业回执。如需校验可移交证据，参阅[离线交接包读取](zh-CN/development/evidence-and-export.md)。

## 定义 Agent 和工作流

|任务|指南|
|---|---|
|选择后端并检查实际角色/模式支持|[后端选择](zh-CN/agents/backends.md)|
|使用可选原生集成|[DeepSeek Harness](zh-CN/agents/deepseek-harness.md) · [ForgeKernel](zh-CN/agents/forgekernel.md)|
|创建或派生不可变专家定义|[Agent 定义](zh-CN/definitions/agents.md)|
|修订/读取完整资源与附件|[共享定义资源](zh-CN/definitions/resources.md)|
|导入、组合、预览和冻结工作流|[组合](zh-CN/definitions/workflows/compose.md)|
|理解数据端口、工作单元和审查职责|[工作流合同](zh-CN/definitions/workflows/contracts.md)|
|检查祖先资源、权限和静态预算|[继承与权限](zh-CN/definitions/workflows/permissions.md)|
|发布精确新版本并分享依赖|[工作流修订](zh-CN/definitions/workflows/revisions.md)|
|明确调用/检查一个受支持的叶及固定 MCP 资源|[叶调用](zh-CN/definitions/workflows/leaf-calls.md)|

静态预览或已安装 preset 不会执行图。逐 binding 的 reasoning 字段请求受支持的级别，不能证明实际使用了该级别。

## 审查和解释原始证据

从[精确本地/PR/MR 材料](zh-CN/review/materials.md)开始，再[调用并汇总冻结的审查者](zh-CN/review/invoke-and-aggregate.md)。[训练代码审查](zh-CN/review/training.md)选择预训练/后训练专家。[证据报告](zh-CN/review/evidence-reports.md)将原始材料转成可读 Markdown/HTML，并明确覆盖限制。

## 训练与测量

使用[优化专家](zh-CN/training/specialists.md)分析负载并[准备提案](zh-CN/training/proposals.md)。进行配对测量时，选择基准作业并授权其请求。为[有界自动驾驶轮次](zh-CN/training/controllers.md)设置指标目标与轮数上限。

## 改进后续任务

[图决策指南](zh-CN/improvement/campaigns.md)介绍 STOP 围栏、原始回执、签名通知及持久等待。

[改进工作流](zh-CN/improvement/workflow.md)连接[来源绑定的复盘候选](zh-CN/improvement/retrospectives.md)、[项目记忆与可选 ReMe](zh-CN/improvement/memory.md)、[可信 Skill 评价/采用](zh-CN/improvement/skills-and-evaluation.md)及[有界来源调研](zh-CN/improvement/research.md)。生成、评价、采用和新任务冻结上下文是独立操作。

## 理解和修改实现

先读[框架导览](zh-CN/architecture/framework-tour.md)追踪从工作流定义到回执的过程，再看[架构概览](zh-CN/architecture/current.md)、[源码地图](zh-CN/architecture/module-map.md)、[组件变更协议](zh-CN/architecture/component-change-protocols.md)、[术语表](zh-CN/GLOSSARY.md)与[协作约定](../CONTEXT.md)。

|参考|用途|
|---|---|
|[结构化格式](zh-CN/architecture/contracts/formats.md) · [内容身份](zh-CN/architecture/contracts/identities.md)|版本化记录及各自独立的编码/摘要合同|
|[CLI/HTTP/控制台](zh-CN/architecture/interfaces.md)|传输与异步视图所有权|
|[数据库迁移](zh-CN/architecture/state-migrations.md) · [测试](zh-CN/architecture/testing.md)|持久数据恢复与尊重证据边界的检查|
|[架构决策](zh-CN/architecture/decisions/)|带日期的决策，当前所有者另行链接|

贡献代码前请阅读[协作规则](../AGENTS.md)与[当前计划](zh-CN/PLAN.md)。

[第三方声明](../THIRD_PARTY_NOTICES.md)
