# 备份与恢复本地任务栈

[English](../../operations/backup-recovery.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

完整任务恢复需要来自同一离线窗口的控制目录、执行配置与状态、Temporal 数据库及业务 Git 仓库。`ergora ops state backup` 仅覆盖控制目录，不会备份登记在其他位置的执行数据，也不会停止服务。本指南结合现有控制目录备份命令与 Linux 上的 GNU tar 完成整栈备份。

## 确定范围并停止写入

将下方 `CONTROL` 设为原数据主目录的实际绝对路径，运行 `ergora --home "$CONTROL" project show PROJECT --raw`，记录项目修订、仓库以及 `registration.definition.execution` 中的 `installation`、`config_directory` 与 `state_directory`。共享同一执行栈的所有项目必须一并纳入；另行记录 Ergora 源码/版本、Python/依赖版本、工具版本与可用认证方式。凭据须私密管理，切勿进入 Git 或公开报告。

停止写入前核对原始图与作业回执，记录待核对的操作。若旧安装保留了外部训练状态，请在同一次离线备份中纳入操作人持有的相应目录。

将下列变量替换为实际登记的绝对路径。本例假设各目录互不重叠；多项目或多栈须列出全部目录并去除重叠。备份目录必须位于这些目录之外，且不得放在会被自动清理的临时存储中。

```bash
CONTROL="$HOME/.local/share/ergora"
CONFIG="$HOME/ergora-local/config"
STATE="$HOME/ergora-local/state"
INSTALLATION="$HOME/ergora-local/installation"
REPO="$HOME/project/my-project"
BACKUP="$HOME/ergora-backups/snapshot-001"
```

|位置|恢复必需内容|
|---|---|
|控制目录|控制 SQLite、项目登记与历史、Skill/Agent/Workflow 资产、来源与调用快照；由 `state backup` 核验清单与领域身份|
|`CONFIG`|完整项目、适配器、权限、后端与服务配置；保留私密配置与认证引用|
|`STATE`|`tasks/`、`ergora/task-*` 意图/尝试/回执/对账、原请求根/回执/产物/批准/围栏、全部账本、Temporal 数据库及边车文件、workspaces、镜像、进程记录与日志|
|业务 Git 仓库|完整 `.git` 与工作树（含未提交文件）；仅靠远端或 `git bundle --all` 无法保留全部运行时工作区|
|执行安装与依赖|兼容参考运行时/Ergora、原解释器/venv 与工具二进制；符号链接仅保存链接本身，须另存链接目标或确保在原路径恢复|

Git worktree 可能通过绝对路径引用原 `STATE` 中的镜像。按实际依赖纳入其他仓库、外置 Git 目录、LFS 对象与工具运行数据；备份时切勿解引用符号链接以致改写原工作区结构。

## 创建并核验离线副本

确认服务与外部作业均已停止后，在同一终端执行以下命令。GNU tar 保留文件、文件/目录权限模式、目录与符号链接目标（Linux 不使用符号链接模式位授权访问）。本配方不承诺保留 ACL/扩展属性、跨平台恢复或在线多数据库一致性快照。

```bash
umask 077
mkdir -p "$(dirname "$BACKUP")"
mkdir "$BACKUP"
ergora --home "$CONTROL" ops state recovery-scope PROJECT --task ORIGINAL_TASK > "$BACKUP/scope.json"
ergora --home "$CONTROL" ops state backup "$BACKUP/control" --offline
ergora --home "$CONTROL" ops state verify-backup "$BACKUP/control"

tar --create --preserve-permissions --file "$BACKUP/execution.tar" \
  --directory / -- "${CONFIG#/}" "${STATE#/}" \
  "${INSTALLATION#/}" "${REPO#/}"
tar --compare --file "$BACKUP/execution.tar" --directory /
(cd "$BACKUP" && sha256sum execution.tar > execution.tar.sha256)
```

对于已登记的本地 Supervisor 栈，`recovery-scope` 列出原根目录、规范 Git 元数据目录以及本地 Temporal 服务使用的 SQLite 文件。打包前须审阅该报告，并将归档目录之外的所有外置 Git 元数据目录、`git.alternate_object_directories` 与 `git.alternate_file_targets` 所列路径，以及数据库或边车文件的 `payload_path` 一并纳入。保留每个符号链接及其目标（含指向 Git 目录的链接）。对于借用 Git 对象的仓库，命令会离线校验可达对象历史。可选 `--task` 记录单个任务经校验的本地创建与提交身份（含已保存 run ID）。请将发现输出作为离线窗口的可信证据私密保存。

该命令在私有临时存储中读取控制目录数据库及任何保留的预写日志（WAL）；若原控制库存在未清理的回滚日志，应先完成离线恢复再采集报告。

任何一步失败即停止，切勿继续搬移原目录或宣称备份可用。`tar --compare` 将归档与当前原目录逐项比对，在此之前切勿重启写入者。保留控制命令输出的清单 SHA，并将归档 SHA 与目录/版本清单保存在可信位置。摘要仅校验传输完整性，不认证备份来源；含凭据备份须按私密文件妥善保管。

## 在同平台原路径恢复

先核验原件与归档，再将现有的 `CONTROL`、`CONFIG`、`STATE`、`INSTALLATION`、`REPO` 及任何单独归档的依赖分别移至新建保留目录；必须保留全部原目录，且恢复目标路径均不得存在。新机器同样要求原绝对路径与匹配运行依赖，JSON 中的路径不会自动改写。先核对符号链接指向的解释器/工具目标与版本；切勿用 `project register` 重建原任务或用新账本替代缺失的所有权记录。

```bash
ergora --home "$CONTROL" ops state verify-backup "$BACKUP/control"
(cd "$BACKUP" && sha256sum --check execution.tar.sha256)
```

确认原目录已妥善保留且每个目标路径均不存在后执行：

```bash
ergora --home "$CONTROL" ops state restore "$BACKUP/control" --offline
tar --extract --preserve-permissions --keep-old-files \
  --file "$BACKUP/execution.tar" --directory /
tar --compare --file "$BACKUP/execution.tar" --directory /
ergora --home "$CONTROL" ops state recovery-scope PROJECT --task ORIGINAL_TASK --expected "$BACKUP/scope.json"
```

仅将刚刚核验通过的可信归档解压到当前用户可写的原路径。`--keep-old-files` 遇到已存在文件会失败，提取失败可能留下部分文件；此时应保持服务停止、保留现场并排查缺失项。控制目录接口具备暂存、二次核验与无覆盖发布能力，但不会让外部 tar 解压变成原子事务。

在写入者仍处于停止状态时，用备份前相同的任务参数执行范围比对；即便 tar 保留了符号链接，SQLite 目标缺失或变动仍会被拒绝。继续核对原任务信封、创建/提交/取消/对账记录、请求/回执/产物摘要、原所有者批准与租约，核查每个业务仓库、镜像与 worktree 的原候选 SHA、引用与未提交状态，并用原数据库工具校验 SQLite 完整性。逻辑数据与任务身份应保持完整，物理数据库页或启动后的日志可能存在差异。

启动较旧备份前，先检查 Temporal 命名空间留存策略：服务端依据恢复库中的原时间戳计算留存期，启动时可能清理超期的已关闭历史。请保留离线备份及必要的历史导出；在恢复栈上启动 Worker 之前，先在隔离副本上使用兼容服务端与能保留所选运行的留存设置演练历史读取。

仅重启所选运行需要的登记服务。继续工作前再次检查原始回执。

原生 Windows 控制目录可使用[Windows 升级与备份命令](../install/windows.md#升级备份与卸载)。本页的 GNU tar / Supervisor 全栈配方适用于 Linux/WSL2；远端 Temporal、MLflow、ReMe、工单系统及变更路径的迁移各有独立恢复流程与验收要求。从控制库显式重建 ReMe 检索投影见[升级与持久数据](../install/upgrades.md#升级与持久数据)。
