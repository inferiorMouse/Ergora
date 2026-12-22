# Ergora

[![Portability CI](https://github.com/inferiorMouse/Ergora/actions/workflows/portability.yml/badge.svg)](https://github.com/inferiorMouse/Ergora/actions/workflows/portability.yml) [![Quality Gates](https://github.com/inferiorMouse/Ergora/actions/workflows/quality-gates.yml/badge.svg)](https://github.com/inferiorMouse/Ergora/actions/workflows/quality-gates.yml) [![Version 0.2.0](https://img.shields.io/badge/version-0.2.0-blue.svg)](pyproject.toml) [![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml) [![License Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green.svg)](LICENSE)

[English](README.md) · 简体中文

**用于代码审查、训练优化提案和候选检查的多智能体工作流。**

Ergora 将项目目标、角色、允许的变更、可信检查与独立审查绑定到原始执行证据。每个项目保留自己的 Git 仓库及可选的只读 tracker 绑定。

通过 CLI、终端驾驶舱（`ergora ui terminal`）和本地 Web 控制台（`ergora ui web`）管理定义、工作流运行及其回执。[文档](docs/README.zh-CN.md) · [当前实现](docs/zh-CN/PLAN.md)

从[九个内置预设](docs/zh-CN/definitions/workflows/compose.md#使用内置领域组合)中选择工作流，或自行组合。独立图与带检查点的 Autopilot 共用执行引擎。[框架导览](docs/zh-CN/architecture/framework-tour.md)从冻结定义追踪到原始回执。

## 快速开始

按[首次验证工作流输入](docs/zh-CN/getting-started.md)冻结 `evidence-report`，离线核验合成输入。生成报告是可选步骤，需要已认证的后端。

在 Linux 上使用 Git、Python 3.11+ 和 venv/pip。将当前源码克隆到新目录。

```bash
git clone https://github.com/inferiorMouse/Ergora.git "$HOME/Ergora"
cd "$HOME/Ergora"
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"

ergora doctor
ergora workflow presets
ergora --help
```

如需打开控制台，运行 `ergora ui web`。从 `ergora ui web` 显示的文件路径读取本地登录令牌，再打开控制台。随包控制台无需 Node 构建或运行时 CDN。已登记候选检查需要 Linux/WSL2 和明确受信任的容器。[控制台登录](docs/zh-CN/operations/console.md#登录本地控制台) · [Windows 安装](docs/zh-CN/install/windows.md)

`control`（默认）、`development` 和 `research` 三种 profile 均安装 Web 控制平面。[安装指南](docs/zh-CN/install/linux.md)介绍各 profile 和离线 wheel。Profile 不会认证 Agent、启动服务或运行训练。复现验收记录时应固定完整 Git 提交；仅凭包版本不能确定源码等价。

## 选择任务

[选择工作流](docs/zh-CN/operations/best-practices.md) · [CLI 参考](docs/zh-CN/reference/cli.md) · [Agent 外围环境与 Skill 精简](docs/zh-CN/operations/agent-environment-reference.md)

|目标|从这里开始|
|---|---|
|定义专家或嵌套工作流|[Agent 定义](docs/zh-CN/definitions/agents.md)和[工作流组合](docs/zh-CN/definitions/workflows/compose.md)|
|采集和审查精确 PR/MR 材料|[审查材料](docs/zh-CN/review/materials.md)，然后[明确调用审查者并汇总](docs/zh-CN/review/invoke-and-aggregate.md)|
|设计和测量训练或推理优化方案|[专家提案](docs/zh-CN/training/proposals.md) · [Autopilot 与内置预设](docs/zh-CN/operations/autopilot.md)|
|在终端驾驶舱操控运行并只读检查 GitHub|[交互式 TUI 与建议卡片](docs/zh-CN/operations/tui-and-themes.md) · [只读 tracker 与 `ops github`](docs/zh-CN/projects/issues.md)|
|运行有界轮次并检查指标目标|[工作流控制器](docs/zh-CN/training/controllers.md)|
|根据原始证据撰写报告|[证据报告](docs/zh-CN/review/evidence-reports.md)|
|审计遥测、轨迹与复盘改进|[改进工作流](docs/zh-CN/improvement/workflow.md)|
|迁移、升级或恢复本地任务栈|[联合备份与恢复](docs/zh-CN/operations/backup-recovery.md) · [升级指南](docs/zh-CN/install/upgrades.md)|

运行图之前，先[配置并认证所选后端](docs/zh-CN/agents/configuration.md)、[登记已提交的业务仓库和可信检查](docs/zh-CN/projects/registration.md)，并冻结所选工作流清单。后端原生登录和可选自定义 API provider 配置沿各自实际支持的路径进行；Ergora 不会登录或复制账号状态。

## 原始候选与独立审查

`ergora review` 根据固定提交生成审查材料。通过 `ergora workflow plumbing candidate-check` 授权与原导出记录绑定的固定检查，并读取作业回执。历史任务仍由原始安装环境管理。[候选检查流程](docs/zh-CN/development/run-and-recover.md)

定义沿结构父链累积祖先 Skill 和上下文，同时逐级收窄权限。有效定义或已保存 manifest 不会执行图。[工作流合同](docs/zh-CN/definitions/workflows/contracts.md)和[权限规则](docs/zh-CN/definitions/workflows/permissions.md)解释支持的投影与限制。

## 当前范围

Ergora `0.2.0` 适用于在单机上对可信项目进行小规模试用。Linux 和原生 Windows 支持控制平面；[Windows 指南](docs/zh-CN/install/windows.md)说明执行边界。固定检查执行器使用当前可信容器和 Unix 用户，没有逐 Agent 的操作系统隔离。

在[有界轮次](docs/zh-CN/training/controllers.md)中，操作人授权基准工具并设定轮数上限和截止时间。采用改动前，须根据原始作业的配对观测评价性能，并检查负载质量。

后端可用性、支持模式、认证、实际执行和业务质量是独立事实。不支持的操作会明确失败。源码检查、wheel 安装、真实服务、模型行为、GPU 结果及候选的 [GitHub Actions](https://github.com/inferiorMouse/Ergora/actions)（`portability.yml`、`quality-gates.yml`）各自保留自己的证据。

## 理解与扩展

[工程演进纪事](docs/zh-CN/chronicles/01-trusted-core.md)用八篇现场复盘追溯设计取舍背后的实验和失败。

从[设计原理](docs/zh-CN/design/overview.md)、[架构](docs/zh-CN/architecture/current.md)、[源码所有权地图](docs/zh-CN/architecture/module-map.md)和[组件变更协议](docs/zh-CN/architecture/component-change-protocols.md)开始。[格式合同](docs/zh-CN/architecture/contracts/formats.md)和[内容身份](docs/zh-CN/architecture/contracts/identities.md)描述各自独立的持久输入与摘要。贡献者应阅读根[协作规则](AGENTS.md)和[当前计划](docs/zh-CN/PLAN.md)。

独立的[编辑器比较示例](examples/editor-comparison/README.md)有自己的 Node 构建要求。通过 `ergora workflow plumbing candidate-check --help` 查看独立固定检查命令。

Apache-2.0。参见 [LICENSE](LICENSE)、[NOTICE](NOTICE) 和[第三方声明](THIRD_PARTY_NOTICES.md)。
