# 读取与冻结项目工单上下文

[English](../../projects/issues.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 读取项目工单上下文

普通项目无需安装参考执行器、启动服务或配置模型，即可读取明确的工单。先用 `ergora project add` 登记业务 Git 仓库，再保存 tracker 绑定，分别配置项目命名空间与 API 地址。下方文件仅保存环境变量名，真实密钥值设置在启动 CLI/Web 服务的同一环境中：

```json
{
  "tool": "gitlab",
  "project": "team/subgroup/repository",
  "api_url": "https://gitlab.com/api/v4",
  "token_env": "GITLAB_TOKEN"
}
```

保存为 `tracker.json` 后运行：

```bash
ergora project show PROJECT --raw
ergora project bind PROJECT tracker --binding tracker.json --revision 1
ergora project issue show PROJECT 7
```

`--revision` 填写 `ergora project show PROJECT --raw` 返回的当前值。GitHub 绑定使用 `"tool":"github"` 与 `"project":"owner/repository"`，默认 API 为 `https://api.github.com`，REST 版本默认固定为 `2022-11-28`（可用 `api_version` 显式选择受支持的日期版本）。GitLab 默认 API 为 `https://gitlab.com/api/v4` 并支持完整子组路径。自托管 API 必须使用 HTTPS（仅回环地址允许 HTTP）。公共工单可省略 `token_env` 匿名读取；若已配置变量名但环境中缺少值，操作会显式失败。未知字段与 URL 中的凭据会被拒绝，接口不跟随重定向。

`ergora project issue show` 参数为 GitHub 仓库 issue number 或 GitLab 项目 issue iid，响应另存全局 native ID，并返回完整标题/正文/标签、原生状态与更新时间、ETag（如有）、原始响应 SHA256、API 地址/命名空间、项目修订/配置摘要及观察时间。正文保持纯文本并标记 `context_only: true`。`show` 不持久化，保存请使用下文的 `capture`；它不扫描远端列表、不读评论、不派工也不回写。ETag、更新时间与摘要仅为观察线索，既不提供写 CAS，也不是任务批准。

`GET /api/projects/PROJECT/issues/7` 与 CLI 共用观察逻辑。已登记的项目须使用登记时的工单类型与命名空间。更新绑定会产生项目新修订，保留历史任务输入。跨安装环境匹配来源时还要单独核对实际 API 主机。

仅接受普通 GitHub issue 与 GitLab 项目 issue；GitHub PR、GitLab 非 issue 类型与不兼容响应会被显式拒绝。每次操作发一次 GET，socket I/O 超时 20 秒、完整响应上限 1 MiB、无自动重试（不保证整次调用墙钟 20 秒）。认证、不可用、重定向、超限与截断失败不会伪装为空工单。详细接口取舍与未验证自托管范围见[项目工单来源](#项目工单来源)。

## 保存工单与关联任务上下文

`capture` 显式读取并保存一份完整、不可变的工单上下文。后续读取已保存快照不要求当前 tracker 或凭据可用，所有命令使用同一控制目录 `--home`。先查当前项目修订，再执行：

```bash
ergora project issue capture PROJECT 7 --revision 2
ergora project issue snapshots PROJECT --limit 20
ergora project issue snapshot PROJECT SNAPSHOT_SHA
```

`capture` 返回 `snapshot.sha256`、`snapshot.first_observed_at` 与本次 `observed_at`。SHA 绑定完整观察与当次 tracker 配置（含 API 基地址、命名空间、工单 number/iid、native ID、正文、响应摘要与项目修订，配置仅保存凭据变量名），首次保存时间不参与内容 SHA。内容与配置相同时重读返回原快照，工单更新产生新快照。GET 期间修改配置仍会保存明确标注原修订的观察。原始 HTTP 响应体不保存，`response.sha256` 仅为其字节摘要。

要将快照关联到已发布的任务，请从登记的执行状态目录 `STATE/ergora/task-creations/TASK.result.json` 读取原始创建回执中的 `intent_sha256`。将其作为 `CREATION_SHA`，同时提供原任务 ID、快照摘要和理由。将示例中的 `2` 换成当前项目修订号。

```bash
ergora project issue link-task PROJECT SNAPSHOT_SHA TASK --creation-sha256 CREATION_SHA --revision 2 --reason "本次工作参考的来源"
ergora project issue links PROJECT --snapshot SNAPSHOT_SHA --limit 20
ergora project issue links PROJECT --task TASK --limit 20
```

任务和快照均可关联多条记录。重复提交已有关系会返回原始时间与理由，即使修订号已过期。新增关系需要当前项目修订号与精确匹配的已发布创建记录。若创建记录缺失或不一致，请在原安装环境核对。`created_revision` 记录创建时的项目修订号。关联仅记录操作者提供的上下文（`context_only: true`、`execution_authorized: false`），不会改写任务输入与批准、派发工作或证明来源归属。

两个列表仅返回有界元数据，完整正文通过单份 snapshot 读取。`--limit` 范围为 1–100；`next_cursor` 非空时原样传入 `--after` 并保持相同项目与过滤条件。分页期间新增且排在游标前的记录须从首页重读；列表查询用于发现已存记录，既不是固定视图，也不是派工去重。capture 响应丢失后可查询本地列表，再次 capture 可能观察到更新内容。

HTTP 与 CLI 共用同一用例，POST 保留本地 Origin 与 `X-Ergora-Request: 1` 保护：

|操作|HTTP 入口与正文|
|---|---|
|保存|`POST /api/projects/PROJECT/issues/7/snapshots`，`{"revision":2}`|
|快照元数据列表|`GET /api/projects/PROJECT/issue-snapshots?limit=20&after=CURSOR`|
|完整快照|`GET /api/projects/PROJECT/issue-snapshots/SNAPSHOT_SHA`|
|关联|`POST /api/projects/PROJECT/issue-links`，`{"snapshot_sha256":"…","task_id":"TASK","creation_sha256":"…","revision":2,"reason":"…"}`|
|关联列表|`GET /api/projects/PROJECT/issue-links?task_id=TASK&snapshot_sha256=SNAPSHOT_SHA&limit=20`（两过滤条件可选，支持 `after`）|

快照与关联保存在控制数据库中，随[离线备份](../operations/backup-recovery.md)保存。外部执行目录须单独备份。上下文关联无法重建任务。[状态迁移](../architecture/state-migrations.md) · [候选评论](candidate-actions.md#为已导出的候选发布工单评论)

## 在页面读取与保存工单

在“工具绑定”中为当前项目选定 GitHub 或 GitLab 来源后，打开“工单来源”，输入工单 number/iid 并点击“读取当前工单”。访问平台必须显式点击，进入页面仅读取本地快照列表。标题、完整正文、native ID、API 来源、项目修订与响应摘要以纯文本展示，并可展开完整记录。

点击“重新读取并保存快照”会重新访问平台并按页面当前项目修订保存；平台内容可能已变化，请核对返回的完整快照。保存不创建或启动任务，也不发送评论、标签或 PR/MR。若项目修订变化，先点击顶部“刷新”再操作。保存结果未确认时先“重新读取列表”核查，不要把响应失败当作未保存。

快照读取器按 SHA-256 显示已保存的原始记录，新观测可能有不同摘要。

## 使用已保存的快照

按 SHA-256 读取不可变快照，准备工作流时选择该快照的确切内容作为上下文。保留来源仓库、工单编号与观测时间。[准备叶节点](../definitions/workflows/leaf-calls.md)

## 项目工单来源

本地跟踪使用 `manual`，显式读取工单可绑定 `github` 或 `gitlab`。API 主机与命名空间标识本次观察。CLI 和 HTTP 共用绑定，只保存凭证变量名。读取快照无需外部执行器。候选操作需要原始创建与导出记录。

本家族新增实现遵循 `IssueBackend` 接口：家族层负责原生路径、请求头、身份与字段投影，在映射表注册并补充组件描述，上层用例不按厂商分支派发。原生工单读取、仓库/精确引用与指定审查读取、评论操作各有明确合同；未实现操作显式拒绝，仅登记组件描述不会使其可用。标签属于可选原生能力，GitLab 严格追加目前仍不支持。

通过[候选操作](candidate-actions.md)处理评论、GitHub 标签、精确引用检查和已有 PR 或 MR 的本地关联。每项操作都有独立回执。本地关联无法确认远端写入或授权再次尝试。该接口不会轮询工单列表，也不会创建或合并 PR 或 MR。

继续阅读：[工作流组合](../definitions/workflows/compose.md) · [观察与回写精确候选](candidate-actions.md)。
