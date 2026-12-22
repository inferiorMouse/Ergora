# 升级或重建持久安装

[English](../../install/upgrades.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 升级与持久数据

升级前先停止控制台、Worker、执行器和其他 CLI 工作，核查在途任务状态，并备份完整的持久目录与业务仓库。用 `ergora ops state info` 检查数据目录。保留原数据目录及其匹配的应用，以便读取或恢复历史运行。具体版本、错误处理与回退步骤见[数据库迁移与恢复](../architecture/state-migrations.md)。

若已有持久数据，请使用支持该数据目录的应用，并在停止相关工作后执行以下命令（Windows PowerShell 路径示例见[Windows 升级与备份](windows.md#升级备份与卸载)）：

```bash
ergora ops state info
ergora ops state backup "$HOME/ergora-backups/snapshot-001" --offline
ergora ops state verify-backup "$HOME/ergora-backups/snapshot-001"
```

备份目录必须是数据目录之外的新目录。工具保存一致的数据库快照、普通文件、文件权限模式与空目录，校验 Skill 与来源快照的领域身份，并返回清单 SHA。它不会提前升级旧库；无数据时 `ergora ops state info` 也不会创建数据库。`--offline` 表示你已停止所有写入者，工具不会代为停止服务或外部作业。

恢复前先将现有数据目录移往他处保留，再运行 `ergora ops state restore BACKUP_DIRECTORY --offline`；使用自定义数据目录时加上全局选项 `ergora --home ORIGINAL_HOME ops state restore BACKUP_DIRECTORY --offline`。首版恢复要求同平台、原绝对路径且目标尚不存在；仅在校验、复制并二次校验通过后才发布目录，绝不覆盖已有目标，同时保留 JSON 中的绝对路径与证据摘要。业务仓库与外部服务须单独恢复和对账。

应用和数据库独立管理版本。完整离线备份应配套保存准确的发行版本、解释器和安装配置。当前版本仅支持 schema 3（`ERG3`），会在备份或迁移前快速拒绝旧版 schema 2（`ERG2`）主目录；如需检查或归档 `ERG2` 主目录，请先使用匹配的 schema 2 版本，再初始化新的 schema 3 主目录。打开主目录前请阅读[迁移与回滚](../architecture/state-migrations.md)。回退时先单独保存新数据，再将原版本及其配套备份恢复到原路径。

## 换机与新项目重建

在新机器上从相同分支或固定提交重新安装，并按目标平台准备 Python、Git、Agent 认证与可选服务。为源码、应用、控制目录与业务 Git 分别选用持久路径：安装路径通过 `ERGORA_INSTALL_ROOT`/`ERGORA_BIN_DIR` 配置，运行数据通过 `ERGORA_HOME` 或全局 `--home` 独立指定。若新环境仅需控制平面，则不必部署完整参考栈。

新项目可沿[快速上手](../getting-started.md)重新登记真实仓库路径、选择后端、导入精确 preset 并准备授权与完整 manifest。相同定义包保留其版本与内容摘要；项目修订、含绝对路径的配置及调用输入归属当前新环境。请分享完整定义包及其精确依赖，页面下载的预览 JSON 不能替代完整 manifest。凭据通过工具登录或外部环境变量重新提供，配置中仅保存变量名。

若需续接历史正式任务，按[联合备份与恢复](../operations/backup-recovery.md)在同平台原绝对路径恢复控制目录、外部 CONFIG/STATE、兼容应用与业务 Git/worktree，再核对原任务/运行、候选、批准与外部作业。`ergora ops state backup` 仅覆盖控制目录，新建项目或重新登记无法恢复原运行身份。本地匹配应用与状态的回退验收也不证明跨机器恢复活动工作流。Windows 与 WSL2 须分别安装，切勿在活跃写入期间共享 SQLite 数据库或互拷 venv。

更换服务的控制目录后，请完整刷新页面再读取当前项目与原操作记录。已有页面表单不保证跨服务端重启继续有效；浏览器缓存仅保存选择项，不能替代服务端意图与回执。

## 可复现 wheel 构建与离线 SSH 升级

使用纯标准库脚本 `scripts/ci/release_deploy.py` 可从干净的分离 Git 工作树构建按位可复现 wheel，并完成复制模式（`UV_LINK_MODE=copy`、`MULTI_NLINK=0`）的本地或 SSH 核验部署：

```bash
python3 scripts/ci/release_deploy.py --build --install-local
python3 scripts/ci/release_deploy.py --wheel ./dist/ergora-*.whl \
  --ssh operator@example-host --remote-offline --remote-no-deps
```

升级断网或内网主机时，可按需附加 `--remote-offline`（设置 `UV_OFFLINE=1`）、`--remote-no-deps`（安装后自动执行 `uv pip check` 校验依赖完整性）以及 `--remote-uv-cache-dir PATH`（复用远端离线 wheel 缓存）。
