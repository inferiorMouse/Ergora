# 限制自动驾驶轮次与基准作业

[English](../../training/controllers.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

内置 `training-optimization-loop` 只有 `root/execute` 和 `root/review`。该预设使用[优化试验设置](../operations/autopilot.md#优化试验)。下例针对自定义图，需要自行定义名为 `feedback` 的反馈节点。

在工作流中定义提案智能体、工具与反馈智能体，在自动驾驶配置中设置 `budget.max_rounds`。每轮运行同一份已冻结的有向无环图。操作人可在叶节点执行前后暂停并核对原始回执。

```yaml
loop:
  feedback_node: root/feedback
  metric: samples_per_second
  comparison: at_least
  target: 120
budget:
  max_rounds: 3
```

反馈智能体在 `artifacts.response` 中返回 JSON 字符串，包含 `metrics`、`experiment_cards` 和 `falsified_constraints`。每条证伪约束引用一张实验卡片。后续轮次从反馈记录读取已验证的卡片与约束。运行保留每轮结果及停止原因。指标比较决定是否继续下一轮。采纳实测结果仍需核对原始证据、完成必需评审并通过配置的验收关口。

工具节点声明 `job.local` 或 `job.k8s`，将 `request` 端口绑定到操作人提供的根输入，并在所属工作流授予命令执行权限。自动驾驶从 `inputs.extra` 获取根输入。本地作业请求包含参数数组 `command` 与时限 `timeout_seconds`。集群作业还需提供镜像、命名空间与上下文。通过 `ergora run start CONFIG --allow-tool job.local` 显式授权。运行记录可核对原操作标识与结果。

工具授权冻结作业图的墙钟截止时间。检查点等待计入该时限。协调进程中断后，通过原运行的推进或停止操作核对作业句柄。集群作业删除后，状态会保持为停止中，直至原有容器组退出。
