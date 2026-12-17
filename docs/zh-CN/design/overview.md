# 设计原则

[English](../../design/overview.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [框架导览](../architecture/framework-tour.md)

## 从定义到决策

预览在授权范围内展开不可变工作流。准入叶节点前冻结已接受的清单及摘要。提案指明待测改动，操作人单独授权基准作业，并在采用前审查与候选绑定的证据。

## 如何追踪实现

|问题|指南|
|---|---|
|进程重启后保留哪些信息？|[存储与身份](storage-and-identity.md)|
|哪些资源和权限传到叶节点？|[组合与提示词渲染](composition-and-definitions.md)|
|如何运行就绪节点、作业与有界轮次？|[执行与数据](execution-and-data-plane.md)|
|回复丢失后如何判断执行权限？|[证据与恢复](authority-evidence-and-handoff.md)|
|哪个组件负责某项改动？|[源码边界与改进](interfaces-governance-and-rsi.md)|
|何时采用强隔离多 Agent 协同、何时保持持久冲刺，以及并行的边界？|[双模式协同与 Harness 原则（ADR 0011）](../architecture/decisions/0011-two-mode-coordination-and-harness-principles.md)|

[框架导览](../architecture/framework-tour.md)追踪冻结工作流进入共享执行内核的过程。
