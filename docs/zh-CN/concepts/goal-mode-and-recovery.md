# 目标模式与故障恢复

[English](../../concepts/goal-mode-and-recovery.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

长周期多 Agent 任务需要两项基础保护：锁定目标前的显式二次确认，以及进程或网络异常时的确定性恢复。

## 两步锁定契约

Ergora 所有会产生状态变更的操作都遵循同一模式：**先预览计算精确摘要，再凭该摘要显式确认**。

- 静态清单通过 `--preview-sha256` 锁定。
- 叶节点准入与调用通过 `--input-digest` 锁定。
- 正式开发计划在编码启动前按精确计划 SHA 锁定。
- 候选检查启动前绑定已登记的验证配置与确切的导出记录。

```mermaid
flowchart LR
  Preview["1. 预览（计算精确 SHA-256）"] --> Confirm["2. 显式确认（传入精确摘要）"]
  Confirm --> Run["3. 按原始 ID 与预算执行"]
  Run -->|"成功"| Inspect["读取原始回执（workflow plumbing graph leaf / 归档）"]
  Run -->|"超时 / 中断 / 失败"| Recover["按原始 ID 或 intent_sha256 对账恢复"]
```

## Goal Mode 当前诚实边界

在终端中，`/goal <目标>` 起草会话目标，`/goal confirm` 锁定该目标。锁定期间会话执行退出检查。自动驾驶使用冻结的运行配置设定目标、预算与检查点。在处理待决检查点前，先读取原始运行。[自动驾驶](../operations/autopilot.md)

## 原身份恢复

当运行超时、崩溃或返回不确定外部状态时，Ergora 会在 `$ERGORA_HOME` 中保留原始任务 ID、运行 ID、`intent_sha256` 与保存的 `runs/` 文件。

- **单叶运行**：离线执行 `ergora workflow plumbing graph leaf PROJECT RUN_ID`。即使 `run.status` 为 `failed`，`workflow plumbing graph leaf` 仍返回退出码 `0`，便于核查 `input.available`、`prompt.available` 与 `result.available`。
- **作业和固定检查恢复**使用原操作标识、后端句柄、截止时间与清理状态。请求结果未知时，先核对原提交再决定后续操作。

## 离线全栈备份

先停止所有写入方。使用 `ergora ops state backup "$BACKUP/control" --offline` 备份 `$ERGORA_HOME`，再用 `ergora ops state verify-backup "$BACKUP/control"` 校验备份包。要[恢复完整任务](../operations/backup-recovery.md)，须在同一离线窗口内一并归档外部执行配置 `CONFIG`、状态 `STATE`、执行环境和业务 Git 仓库。

## 延伸阅读

- [提交并观察原运行](../development/run-and-recover.md)
- [监管有界轮次](../training/controllers.md)
- [备份与恢复本地任务栈](../operations/backup-recovery.md)
