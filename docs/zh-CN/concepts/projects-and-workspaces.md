# 项目与工作空间

[English](../../concepts/projects-and-workspaces.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

Ergora 将你的业务代码仓库与控制平面状态、运行时工作区清晰分离。这一边界既能保持项目历史干净，也让故障恢复具备明确对象。

## 三个独立存储位置

轻量项目使用前两处存储。登记执行环境后还可以使用第三处。

1. **业务 Git 仓库**：你的代码仓库（例如 `demo-opt` 对应的 `$WORK_DIR/demo-repo`）。Ergora 读取固定提交并导出独立候选分支，不会直接改写你当前检出的工作区。
2. **控制主目录（`ERGORA_HOME`）**：本地 SQLite 状态、项目登记、Agent 与工作流定义、冻结清单以及保存的 `runs/` 运行回执。
3. **外部执行状态（`STATE`）**保存已登记安装的执行账本、工作树、进程日志。

```mermaid
flowchart LR
  Repo["业务 Git 仓库（demo-opt）"] -->|"固定提交与只读规范"| Control["控制主目录（ERGORA_HOME）"]
  Control -->|"显式批准与精确摘要"| State["外部执行状态（STATE）"]
  State -->|"导出候选分支"| Repo
  State -. "原始回执与归档" .-> Control
```

## 轻量登记与统一登记

Ergora 支持两级项目登记方式。

- **轻量项目（`ergora project add`）**：登记项目 ID、仓库路径与工具绑定。该级别支持静态组合、单叶调用（`run-input`）、长期记忆、Skill 与本地控制台。
- **统一登记（`ergora project register`）**：进一步声明规范化的执行目录（`installation`、`config_directory`、`state_directory`）、允许写域与可信检查命令，用于正式六阶段开发任务。

## `demo-opt` 实操示例

在[新手入门指南](../getting-started.md)中，一条命令即可将 `demo-opt` 登记到合成 Git 仓库：

```bash
ergora project add demo-opt --repo "$WORK_DIR/demo-repo"
```

执行需要修订号的更新前，用 `ergora project show demo-opt` 读取当前修订号。静态工作流预览独立于项目，标识定义与授权。在 `text-only` 模式下运行 `root/author` 时，Ergora 会在新建的空工作目录中执行，不会改动 `$WORK_DIR/demo-repo`。

## 候选分支与备份边界

正式开发任务会将可审查变更导出到独立本地分支，不会自动合并或推送到远端。控制主目录备份（`ergora ops state backup "$BACKUP/control" --offline`）仅覆盖 `$ERGORA_HOME`；要[恢复完整任务](../operations/backup-recovery.md)，须在同一离线窗口内一并归档外部执行配置 `CONFIG`、状态 `STATE`、执行环境和业务 Git 仓库。

## 延伸阅读

- [登记项目](../projects/registration.md)
- [备份与恢复本地任务栈](../operations/backup-recovery.md)
- [工单上下文](../projects/issues.md) · [候选操作](../projects/candidate-actions.md)
