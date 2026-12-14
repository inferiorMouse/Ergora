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
ergora project memory sync my-project
```

SQLite 基线按词项包含匹配检索，不提供向量嵌入或自动事实提取。删除操作会清除应用中的历史正文与来源并保留删除标记，独立备份须另行处理。备份完整 `ERGORA_HOME` 前应先停止写入；在新设备上使用该目录即可恢复项目配置、记忆与证据。若项目路径发生变化，请为新设备登记匹配的项目路径，而不要将未知路径视作原 checkout。

### 可选 ReMe

ReMe 是独立服务，并非默认 Python 依赖。受支持接口对应[固定官方提交](https://github.com/agentscope-ai/ReMe/tree/1e51e0dc1b1effe60f7ee425298f3b6f8ef4cbd9)。请在独立 Python 3.11+ 环境中安装该版本，避免影响 Ergora 及现有训练依赖：

```bash
python3 -m venv "$HOME/.local/share/ergora-reme-venv"
"$HOME/.local/share/ergora-reme-venv/bin/pip" install 'reme-ai[core] @ git+https://github.com/agentscope-ai/ReMe.git@1e51e0dc1b1effe60f7ee425298f3b6f8ef4cbd9'
"$HOME/.local/share/ergora-reme-venv/bin/reme" start workspace_dir="$HOME/.local/share/ergora-reme/my-project" service.port=2333
```

ReMe 的安装与服务运行须在目标环境中单独验收。依赖与资源需求遵循该固定版本；基础 BM25 与文件操作不需要模型密钥，自动抽取则需要配置 ReMe 模型。每个需要隔离的项目应使用独立的工作区与服务实例。

将以下 JSON 保存为 `memory-binding.json`，再以当前项目修订保存绑定：

```json
{"tool":"reme","endpoint":"http://127.0.0.1:2333"}
```

```bash
ergora project bind my-project memory --binding memory-binding.json --revision CURRENT_REVISION
ergora project memory sync my-project
ergora project memory search my-project 'deployment port'
```

如需网关认证，可添加 `"token_env":"REME_TOKEN"`，其值仅从运行时进程环境变量读取。选择此后端后，有效项目记忆会同步至已配置服务，来源与修订历史仍保留在本地。同步过程保留重试标记并显式报告响应失败；写入服务文件不代表异步索引已可检索。切换后端不会删除旧投影，后续同步会继续维护已登记投影。删除记忆后运行 `memory sync` 并确认所有原端点返回成功。共享 ReMe 服务中的项目路径过滤不构成多租户身份隔离。

本轮验证仅覆盖协议夹具与本地语义，未运行完整 ReMe 或自动 hook，也不宣称记忆提升模型质量。

若同一端点的 ReMe 工作区被清空或因迁移重建，请运行 `ergora project memory sync my-project --rebuild` 重写有效投影；普通同步依赖上次写入确认，仅发送增量变更。轮换凭据环境变量时，先保存新绑定并同步一次后再吊销旧变量；镜像会保留新变量名，确保切回本地存储后删除操作仍可传播。检索使用官方 `search_filter.paths` 在截断前限定候选，再对照当前本地文本重新校验返回路径。

## 记忆有效期与检索

记忆可设置带时区的 ISO 8601 到期时间，并以 UTC 存储。一旦服务端观察时间到达到期时刻，记忆即退出新检索，同时保留正文与历史。默认 `memory list`、仪表盘与 `memory search` 仅返回当前有效修订。`memory catalog` 或 `GET /api/projects/PROJECT_ID/memory-catalog` 显式读取全部状态、原记录与 `observed_at` 供审阅，不构成自动召回。该观察代表单一时刻，此后记录仍可能到期。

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

ReMe 同步无需定时器即可移除已到期/已删除投影。远端检索返回后会重新核对本地有效性与修订号，丢弃在途到期、删除或更正的命中，远端正文永不作为权威版本。Watcher 延迟仍会影响远端索引清理，不保证瞬时删除，必要时可显式同步或重建。

当前数据库采用单一基线 schema 2。**请先停止旧 CLI 任务、控制台与 Worker，再统一升级并显式重启。** 重新打开的旧客户端会拒绝新基线，已打开的旧写者会被写入围栏触发器拒绝。SQLite 无法撤销旧读者已取走的资料或缓存，新旧进程不得并发共用同一目录。回退须在原目录恢复升级前的完整离线备份，新版本产生的数据应另行保留。

## 本地共享案例库

在任意工作区使用已安装的 `ergora` 命令，并通过 `--library` 传入同一现有本地目录的绝对路径。共享命令直接读写该目录下的 `cases/` 树，独立于项目登记、`ERGORA_HOME` 和 ReMe。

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
