# 管理项目记忆与共享案例

[English](../../improvement/memory.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 项目记忆

默认 `{"tool":"sqlite"}` 是无需额外服务的持久化基线，支持记忆存储、来源记录、修订、更正与检索。例如：

```bash
ergora project memory save my-project --text note.md --source git:docs/design.md --source-revision COMMIT_SHA
ergora project memory list my-project
ergora project memory search my-project 'deployment port'
ergora project memory history my-project MEMORY_ID
ergora project memory save my-project --id MEMORY_ID --revision 1 --text corrected.md --source git:docs/design.md --source-revision NEW_COMMIT
ergora project memory restore my-project MEMORY_ID --from-revision 1 --revision 2
ergora project memory delete my-project MEMORY_ID --revision 3
```

SQLite 基线按词项包含匹配检索，不提供向量嵌入或自动事实提取。删除操作会清除应用中的历史正文与来源并保留删除标记，独立备份须另行处理。备份完整 `ERGORA_HOME` 前应先停止写入；在新设备上使用该目录即可恢复项目配置、记忆与证据。若项目路径发生变化，请为新设备登记匹配的项目路径，而不要将未知路径视作原 checkout。

## 记忆有效期与检索

记忆可设置带时区的 ISO 8601 到期时间，并以 UTC 存储。一旦服务端观察时间到达到期时刻，记忆即退出新检索，同时保留正文与历史。默认 `ergora project memory list`、仪表盘与 `ergora project memory search` 仅返回当前有效修订。`ergora project memory catalog` 或 `GET /api/projects/PROJECT_ID/memory-catalog` 显式读取全部状态、原记录与 `observed_at` 供审阅，不构成自动召回。该观察代表单一时刻，此后记录仍可能到期。

```bash
ergora project memory save my-project --text observation.md --source git:docs/design.md --source-revision COMMIT_SHA --expires-at 2027-01-01T00:00:00+08:00
ergora project memory list my-project
ergora project memory catalog my-project
ergora project memory search my-project "性能基线"
# 更正省略到期时间时，保留最新修订的期限。
ergora project memory save my-project --text correction.md --source git:docs/design.md --source-revision NEW_COMMIT_SHA --id MEMORY_ID --revision CURRENT_REVISION
# 显式移除到期时间；也可用 --expires-at 指定新时间。
ergora project memory save my-project --text correction.md --source git:docs/design.md --source-revision NEW_COMMIT_SHA --id MEMORY_ID --revision CURRENT_REVISION --no-expiry
```

既有 HTTP 保存接口 `POST /api/projects/PROJECT_ID/memories` 接受可选的 `expires_at`：省略时更正保留原期限、新建无期限；显式传入 `null` 移除期限。设置新时间会创建新修订并继续校验原修订。恢复历史修订会复制该修订的到期时间（包括已过期时间），恢复本身不续期。删除按原规则不可逆地清空全部历史正文与来源；已归档输入与独立备份各自保留。

当前数据库采用单一基线 schema 3。**请先停止旧 CLI 任务、控制台与 Worker，再统一升级并显式重启。** 重新打开的旧客户端会拒绝新基线，已打开的旧写者会被写入围栏触发器拒绝。SQLite 无法撤销旧读者已取走的资料或缓存，新旧进程不得并发共用同一目录。回退须在原目录恢复升级前的完整离线备份，新版本产生的数据应另行保留。

## 本地共享案例库

在任意工作区使用已安装的 `ergora` 命令，并通过 `--library` 传入同一现有本地目录的绝对路径。共享命令直接读写该目录下的 `cases/` 树，独立于项目登记和 `ERGORA_HOME`。

```bash
ergora project memory shared search 'Task MCP requires the optional dependency' --library "$case_library" \
  --technology ergora-task-mcp --environment linux --version 0.2.0
ergora project memory shared show task-mcp-missing-sdk --library "$case_library" \
  --revision 1 --sha256 SHA256_FROM_SEARCH \
  --technology ergora-task-mcp --environment linux --version 0.2.0
```

检索默认返回最多 5 条当前匹配，`--limit` 可设为 1 至 20。每条匹配包含 ID、修订、完整 Markdown 的 SHA-256、状态、来源，以及不超过 512 UTF-8 字节的标题/签名/摘录。查询中包含完整错误签名时，该命中排在标题与别名匹配之前。传入 `--project`、`--technology`、`--environment` 或 `--version` 后，`applicability_match` 返回 `matched`、`incompatible` 或 `unknown` 并列出不匹配或缺失的事实。项目、技术与环境标签不区分大小写，版本按精确字符串比对。`unresolved` 案例记录待确认问题与下一步诊断。

两个读取命令均在标准输出返回 JSON。`show` 在 `record` 中返回当前元数据，在 `markdown` 中返回精确 Markdown（文件上限 65,536 字节）。同时传入 `--revision` 与 `--sha256` 可核验检索选中的精确版本。无符合条件的案例时检索返回空 `results` 数组；未知案例或过期固定读取以退出码 2 退出并在标准错误输出诊断。过期或撤回的案例退出新检索：此时不带固定参数的 `show` 返回当前元数据与 `markdown: null`，带固定参数的 `show` 拒绝读取。

### 发布已审阅的案例

将草稿保存在案例库 `cases/` 之外，采用 UTF-8 Markdown，并在两行 `---` 之间填写 JSON front matter，包含稳定小写 ID、修订、标题、别名或错误签名、适用性、状态、来源与 `expires_at`。适用性须指定项目或技术、环境以及非空的精确版本列表；每条来源含可共享的 `uri` 与固定 `revision`（如 `git:docs/design.md` 或 HTTPS URL，库按文本保存）。到期时间使用带时区的时间戳，无期限填 `null`。正文记录症状、原因或待确认问题、处理或下一步诊断以及核验方式。参见[示例案例](../../../tests/fixtures/shared-task-mcp-missing.md)。

审阅草稿时记录完整 Markdown 的 SHA-256，发布器会对照待发布字节核验该摘要：

```bash
ergora project memory shared publish ./reviewed-case.md --library "$case_library" --expected-revision 0 \
  --sha256 REVIEWED_SHA256
```

首次发布在所选目录中初始化 `cases/`。新案例从修订 1 开始并使用 `--expected-revision 0`；更正或撤回须保留同一 ID、将草稿修订递增 1 并以当前修订作为 `--expected-revision`，状态可选 `verified`、`unresolved` 或 `withdrawn`。单一加锁发布器以 `cases/ID/REVISION/case.md` 公开每个完整修订。若发布中断，先核对当前修订与摘要再重试。请在暂停发布时单独离线备份完整共享案例库目录，独立于 `ERGORA_HOME` 备份。

继续阅读：[将复盘带入后续任务](workflow.md) · [工作流组合](../definitions/workflows/compose.md)。
