# 图执行与作业数据

[English](../../design/execution-and-data-plane.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计哲学与第一性原理](overview.md)

## 有界工作体

独立与带检查点的运行共用 `graph.kernel.run_window`。每次轮询时，所有者先处理已完成项，再按剩余并发额度预留依赖已满足的节点，然后分派。`LoopNode` 在无环图体外设置正整数轮次上限，优先检查 STOP。具名指标达到 `at_least` 或 `at_most` 目标时可提前结束。经校验的实验卡和已证伪约束向下一轮传递反馈。[有界轮次](../training/controllers.md)

## 作业请求与句柄

作业工具在显式 shell 和工具授权下使用已选择的根请求。`JobRunner` 协议提供 `submit`、`observe`、`cancel` 和 `fetch_artifacts`。提交后应保存返回的句柄。本地运行器监督原进程树，Kubernetes 则将观测绑定到批处理作业的 UID 和所属 Pod。提交结果不确定时须保留原身份。请求取消与确认释放分别记录。[作业运行器](../operations/autopilot.md#分离执行与作业恢复)

专家基准流程通过原作业回执核对所选候选、有效参数、配对样本与质量。[基准工作流](../operations/autopilot.md)

## 叶节点测量

分派回执的 `resource_meter` 记录墙钟毫秒数、编译后的 UTF-8 提示词字节数、剩余容量与轮次索引。状态汇总各修订中已完成的尝试，缺失的测量值保留为 null。字节数衡量提示词大小，供应商分词及 KV 缓存命中情况须另外观测。
