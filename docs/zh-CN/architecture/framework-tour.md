# 从定义追踪工作流到回执

[English](../../architecture/framework-tour.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [架构合同](current.md)

## 冻结输入

用 `ergora workflow presets` 从七个预设中选择。安装会解析版本化根定义、嵌套工作流、Agent 及共享 Skill。按授权生成预览，检查展开路径，再冻结该预览摘要。后续准入使用清单固定的输入。[快速上手](../getting-started.md)

## 分派就绪叶节点

独立运行器 `agents.workflows.graph_execution` 和 Autopilot 调度器均调用 `graph.kernel.run_round`。所有者先处理已完成工作，再按剩余全局及祖先并发限额预留依赖已满足的节点。原始预留先于发送。`definitions.workflows.RENDER_POLICY` 将共享资源和任务上下文置于本次分派文本之前。`resource_meter` 为该次尝试记录字节数、剩余容量、耗时毫秒数及轮次。

## 决定下一轮

`graph.loop.LoopNode` 检查 STOP 并执行原始轮次上限。配置指标目标时，按指定方向比较有限观测值。实验卡与已证伪约束承载经过校验的反馈。Temporal 调用方可在原截止时间内保存检查点、等待或接续运行。[有界轮次](../training/controllers.md)

## 观察原始作业

命令作业需要选定的根请求、shell 权限和显式工具授权。保存后端句柄以查询、取消作业并读取产物。应答丢失后，通过原句柄核对本地进程或 Kubernetes Job UID 及其 Pod。[模块地图](module-map.md)
