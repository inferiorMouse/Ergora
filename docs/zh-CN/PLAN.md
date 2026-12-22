# 当前实现与交付计划

[English](../PLAN.md) · 简体中文 · [文档索引](../README.zh-CN.md)

[协作约定](../../AGENTS.md) · 历史结果仅适用于原始范围。

## 当前交付

[模板工坊和可选设计评议](operations/autopilot.md#模板工坊与宿主检查)现已冻结设计交接，并在独立审计前核验获胜归档。[证据报告](review/evidence-reports.md)在调用和回放时按原始授权核对引用。真实模型质量和采纳仍需独立证据。

当前版本仅支持统一 schema 3（`ERG3`），会在备份或迁移前快速拒绝旧版 schema 2（`ERG2`）数据库。备份、恢复与匹配版本检查说明见[数据库迁移与回滚指南](architecture/state-migrations.md)。

每个叶节点独立设置推理强度，推进试验版本须有独立测量。[自动驾驶指南](operations/autopilot.md#优化试验)说明核验程序和对账方式。执行节点默认仍使用 `high`。

通过[工作流控制器](training/controllers.md)配置有界轮次。使用原操作 ID 查看[固定候选检查](development/run-and-recover.md)。[实验反馈与核验](reference/cli.md#9-实验反馈与核验)说明签名回执恢复方式。

保留原始候选、可信检查、独立审查和逐层收紧的权限。外部发送前持久化尝试，按原始标识对账未知结果，保持预算不可续期并清理自有进程。

源码、已安装软件包和线上服务分别验证。性能与质量结论须有冻结工作负载和候选在目标环境中的实测证据。参见[源码所有权地图](architecture/module-map.md)和[组件变更协议](architecture/component-change-protocols.md)。
