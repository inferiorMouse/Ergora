# 控制平面数据库迁移与回滚

[English](../../architecture/state-migrations.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

`ergora.storage.state.State` 拥有本地 SQLite 基线初始化与连接校验；各领域模块继续拥有各自的 SQL 查询、修订冲突检测与事务边界。数据库 schema 版本独立于 Python 包版本（当前发布版本为 `0.1.0`）、项目 JSON 版本与正式工作流契约版本。

## 初始化与所有权

当前数据库 schema 版本为 **2**，由 `storage/state.py` 中的单一基线初始化器创建。当前数据库包含 25 张应用表；针对已知表的 `INSERT`、`UPDATE`、`DELETE` 由 75 个写入围栏触发器保护。

| Schema 版本 | 内容 | 应用表数量 |
| --- | --- | --- |
| 2 | 一次性初始化全部 25 张应用表（`projects`、`agent_runs`、`memories`、`memory_mirrors`、`skill_*`、`evaluation_*`、`optimizations`、`research_*`、`source_*`、`drafts`、`kernel_runs`、`issue_*`、`candidate_review_links`、`autopilot_runs`、`autopilot_events`、`external_operations` 和 `artifact_blobs`）、关联目标索引以及 75 个写入围栏触发器 | 25 |

对于列布局匹配的既有无版本（`user_version: 0`）数据库，既有数据行、JSON 字节、原有 SQL 语义以及额外用户对象均完整保留；列布局不匹配或 schema 版本不受支持的数据库会被直接拒绝，不会改写既有数据。已处于当前版本的数据库不会重复初始化，也不会产生额外的备份。应用表数量与触发器数量不计入额外用户对象。

请使用支持 `STRICT` 表的 SQLite 3.37 或更高版本。每个连接启用外键。可写连接使用 WAL 和 `synchronous=FULL`，写入方以 `BEGIN IMMEDIATE` 显式开启短事务。只读连接使用 `mode=ro`，可以直接读取已提交的 WAL 数据。切换基线前请保留原程序和完整主目录，使用新目录启动。旧版运行目录不会自动导入。

`artifact_blobs` 以 SHA-256 为键。小于 65,536 字节的内容直接存入表中。更大的内容先写入并同步到 `blobs/<摘要前两位>/<摘要>`，再提交数据库引用。读取及恢复演练都要核验内容长度和摘要。备份还会执行 `integrity_check` 和 `foreign_key_check`。

```mermaid
flowchart TD
  Open["打开持久化 State"] --> Lock["跨进程初始化锁"]
  Lock --> Version{"数据库版本"}
  Version -->|"当前版本"| Ready["连接校验版本并注册写入者函数"]
  Version -->|"不支持版本"| Stop["显式拒绝，请使用兼容版本"]
  Version -->|"未初始化 schema 0"| Backup["备份并校验原数据库"]
  Backup --> Tx["BEGIN IMMEDIATE 并核对 data_version"]
  Tx --> DDL["初始化基线表与写入围栏，写入 ERG2 与版本 2"]
  DDL --> Commit["在同一事务内提交"]
  Commit --> Ready
  Backup -->|"失败"| Rollback["回滚，不继续升级"]
  DDL -->|"失败或中断"| Rollback
```

DDL 仅在存储初始化阶段执行。工单、记忆、Skill、评测、优化、调研、草稿与内核模块均不自行执行 `CREATE TABLE`；系统也不引入 ORM 或通用记录包装层。新代码在每次建立连接时都会核验数据库版本；已存在的 `State` 实例无法忽略后来出现的不支持版本。读取、比较并更新修订号仍保留在各领域的 `BEGIN IMMEDIATE` 事务中，初始化锁不能替代业务事务。

## 升级前备份

升级前，请先停止 CLI 任务、控制台、调研任务 与可选执行器，并对在途外部工作完成对账，然后备份整个持久化主目录（home）。SQLite 与本地资产、业务仓库、完整参考分发包以及 Temporal / MLflow 状态各自需要对应的备份。在文件仍在变更时复制目录不能视为一致的恢复点。

初始化非空无版本数据库时，会在控制主目录的 `backups/` 下创建 `schema-v0-<随机标识>.sqlite3`。单次打开只保存一份原始数据库快照。只读连接通过 SQLite backup API 捕获原始数据库，包含已提交的 WAL 数据。临时 `.part` 文件通过 `integrity_check` 后才会转为正式文件。随后初始化连接获取写锁并核对 `data_version`，拒绝在备份期间发生变更的数据库。若备份失败，初始化不会开始；初始化本身也不改写既有业务行或文件资产。

该自动备份文件仅包含数据库本身，不包含 Skill 目录、来源快照、运行输出或外部服务状态。它代表升级前的数据库恢复点，升级后新增的数据不会自动出现在这份旧快照中。完整的离线资产备份与校验属于独立恢复流程，不能用单个 `.sqlite3` 文件代替。

迁移步骤与 `user_version` 在同一显式事务内提交；若中途中断，依赖 SQLite 日志恢复原状。失败错误信息会标明已完成的数据库备份路径，或明确说明不存在完整备份；切勿使用遗留的 `.part` 文件。应保留失败原因、确认磁盘与原数据库可用性后再用兼容程序重新打开，切勿为了制造升级成功假象而删除未知状态。

## 完整离线备份与恢复

`ergora ops state info` 在不创建也不升级数据库的前提下读取版本。`state backup DIRECTORY --offline` 直接对原始 SQLite 执行备份，可用于 schema 0 升级前；`state verify-backup DIRECTORY` 不要求原主目录仍然存在。这些命令默认使用 `ERGORA_HOME` 或平台用户数据目录；全局 `--home` 显式指定目标位置，与常规 `State` 采用相同的路径解析逻辑。

以下流程由 `ergora.operations.backups` 负责，CLI 仅解析参数并输出结果：

```mermaid
flowchart LR
  Offline["停止写入与外部工作"] --> Lock["初始化锁与只读 data_version 检查"]
  Lock --> Snapshot["DB backup API + 普通文件复制"]
  Snapshot --> Verify["清单 / SQLite / Skill / 来源身份校验"]
  Verify --> Publish["发布新备份目录"]
  Publish --> Stage["原主目录不存在时暂存恢复"]
  Stage --> Recheck["复核清单与资产"]
  Recheck --> Restore["发布至原主目录"]
```

备份结果是一个包含 `manifest.json` 与 `data/` 的目录，其根目录按用户私有权限创建。清单遵循 `state-backup.json`（Draft 2020-12），版本号严格为整数 `1`，记录原始主目录路径、平台、数据库 schema 版本、创建时间、每个文件的大小 / SHA-256 / 权限位以及空目录列表。`manifest.json` 原始 UTF-8 字节的 SHA-256 作为快照身份返回，不会改变既有的评测、Skill 或正式契约摘要。

控制平面数据库通过 SQLite backup API 获取全部已提交数据（包含 WAL）；快照成为独立数据库文件，不重写原库的领域数据行或 JSON 内容。根目录下的控制平面数据库旁挂文件与 `.schema.lock` 不单独复制。其余普通文件、子目录、运行输出与已有迁移快照均按文件清单保存；数据资产中的符号链接、Windows junction / 重解析点以及特殊文件会被显式拒绝，并在进入子目录前先行检查。备份目标必须是位于主目录之外的新路径，以避免递归打包自身。

复制前后会比对源文件清单、核验复制内容，然后对暂存备份做完整校验：SQLite 核验完整性、基线应用标识与版本号；Skill 目录复用原有 `digest_tree`（包含可执行位）；来源文本 SHA 必须与数据库 `source_snapshots` 匹配；工单与回写领域在统一基线 schema 2 上核验全部快照、任务关联、回写、观察与审查关联记录、内容摘要、SQL 列与引用关系（尚未初始化表的 `user_version: 0` 数据库仍可离线校验）。任何新增、篡改、缺失或多余的文件/目录、权限位变化或领域身份不一致都会被拒绝；复制失败不会发布半成品目标。需要明确的是，上述检查均以写入方已停止为前提，并不提供跨文件的在线事务保证。

恢复操作先校验备份包，再在目标路径的父目录下暂存副本，复核清单身份与全部内容无误后才发布到原始主目录。恢复要求同平台、原始绝对主目录路径且目标位置当前不存在，不会自动重定位或覆盖既有数据；用户应先将现有主目录移至持久化存储的其他位置保留。恢复数据库会保留其原始版本；未初始化的 `user_version: 0` 数据库仅在 `State` 正式打开时初始化为基线 schema 2，不支持的历史基线则会原样拒收而不改写已恢复文件；`state info`、备份与备份包校验自身不会修改数据库。中断的暂存可能遗留临时目录，切勿将其当作已完成备份或主目录使用。

备份清单仅覆盖控制平面主目录中的本地文件，不代表业务仓库、模型认证、外部评测器、Temporal / MLflow、参考运行时状态或远端 ReMe 也已恢复。恢复后仍需核查这些路径、可信文件与在途任务，切勿让运行时状态行触发自动重复提交。ReMe 检索投影可通过既有的显式重建命令恢复，不修改权威记忆数据。

## 旧程序访问防护与回滚

不检查 `user_version` 的无版本写入程序无法单靠版本号阻止。结构初始化在设置 `user_version = 2` 的同时写入 `PRAGMA application_id`（`0x45524732`），并为全部 25 张已知表创建 `INSERT`/`UPDATE`/`DELETE` 触发器（共 75 条写防护），要求连接通过 `ergora_writer_schema_version()` 提供匹配的基线写入令牌。当前 `State` 注册该基线令牌，并在每次连接时核验应用标识、schema 版本、表结构、索引与触发器；缺少该函数或返回其他值（包括归并前 `v1`–`v6` 旧二进制）的连接都会被拒绝写入这些表。原始 SQLite 只读查询不依赖写入函数，且 Ergora 在获取写锁或触发 WAL checkpoint 之前即拒绝不支持的历史数据库。

该机制用于防止已知旧二进制程序对数据库执行 DML 写入，并不能隔离同一系统用户，也不能阻止旧进程写入普通文件、运行 Agent 或提交外部作业。因此停止旧服务是升级流程的必要组成部分。手工注册该函数、删除触发器或手工调低 `user_version` 均不是受支持的降级方式。

如需回退至旧版程序，请先停止全部新旧进程，单独备份并保留当前完整主目录，再将匹配的升级前数据库与文件资产恢复到原路径，最后启动对应旧版本。旧快照不包含升级后的变更，切勿用其覆盖当前数据的唯一副本；仅执行 `git revert` 无法回滚已升级的数据。目录中的运行记录包含绝对路径与可信评测器身份，切勿静默改写 JSON 或摘要以迁就不同路径。外部 ReMe 属于可重建检索投影，恢复后可执行 `ergora project memory sync PROJECT --rebuild` 重建，权威记忆与修订版始终来自本地数据库。完整任务栈还需按[联合备份指南](../operations/backup-recovery.md)保存外部执行目录与服务状态。

操作人的离线备份应包含旧安装留存的外部训练状态。SQLite 迁移仅覆盖控制数据库。
