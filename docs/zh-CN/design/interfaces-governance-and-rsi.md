# 源码边界与改进

[English](../../design/interfaces-governance-and-rsi.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计哲学与第一性原理](overview.md)

## 依赖规则

[模块地图](../architecture/module-map.md)列出 14 个职责包。图内核调度就绪任务，项目策略、Agent 调用、作业执行与证据核验各有其所有者。

## 采纳改动

复盘可依据原始证据生成候选 Skill、工作流或记忆。使用选定输入检查候选、审阅结果，并在支持的入口显式采纳。后续运行冻结新的资源身份。恢复已有运行时沿用原输入和预算。[改进工作流](../improvement/workflow.md)
