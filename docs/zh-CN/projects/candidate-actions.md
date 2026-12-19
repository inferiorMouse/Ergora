# 观察与回写精确候选

[English](../../projects/candidate-actions.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 为已导出的候选发布工单评论

使用产出候选的安装所记录的确切任务、运行、提交及导出意图。观测或回写工单时保留这些原始回执。

```bash
ergora project show PROJECT --raw
ergora project issue writeback-prepare PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA
# 检查返回的完整 intent：来源、actor_id、原 task/run/candidate/export、body 与 intent_sha256。
ergora project issue writeback-send PROJECT INTENT_SHA --revision REVISION --confirm
ergora project issue writeback-status PROJECT INTENT_SHA
```

`prepare` 仅读取身份并保存在本地，不发布评论。`send` 仅发送已保存正文，发送时无法改写；固定正文包含候选与本地导出分支，不复制工单指令，也不宣称远端分支或合并已完成。同一个来源/任务/运行/候选操作只有一个意图，重复 prepare 返回原记录，不能用新请求 ID 绕过。无关 Agent 配置修订后可使用当前修订，但原 tracker 绑定、来源与导出身份必须不变；绑定或发送账号变更会拒绝未发送意图。发送期间项目修订变化会使最终确认保存失败且原 attempt 保持 `unknown`，即使以新修订再次 send 也不会重发。

`acknowledged` 表示单次 POST 完整 201 响应中的正文、作者与原生目标均已核对且结果保存成功。`send` 仅在此状态返回退出码 0，HTTP 调用方亦须核查业务 status。`prepared` 表示尚未保存 attempt；attempt 在 POST 前提交，此后任何响应丢失、不完整或中断都会留下 `unknown`（含可能尚未发出的中断窗口），再次 send 不会补发。`status` 仅读本地，不访问 tracker。

若远端结果未知，显式观察某条当前评论或一页列表：

```bash
ergora project issue writeback-observe PROJECT INTENT_SHA --comment-id COMMENT_ID
ergora project issue writeback-observe PROJECT INTENT_SHA --page 1
```

每页列表最多 100 条，沿返回的 `next_page` 手动续读，每次至多一页。匹配标记、完整正文与作者仅证明当前可见事实；复制、编辑、删除或空页均不能证明原请求成功或从未发出。观察不会将 `unknown` 升级为 `acknowledged`、不会改写旧回执，也不会开放重试槽位。如需人工处理，先核查远端事实并保留原 `unknown` 记录，切勿新建任务伪装重试同一请求。

CLI 与 HTTP 共用同一用例，POST 保留 Origin 与 `X-Ergora-Request: 1` 保护：

|操作|HTTP 入口与正文|
|---|---|
|准备|`POST /api/projects/PROJECT/issue-writebacks`，`{"revision":2,"task_id":"TASK","run_id":"RUN_ID","candidate_sha":"…"}`|
|离线状态|`GET /api/projects/PROJECT/issue-writebacks/INTENT_SHA`|
|发送|`POST .../issue-writebacks/INTENT_SHA/send`，`{"revision":2,"confirm":true}`|
|观察|`POST .../issue-writebacks/INTENT_SHA/observe`，`{"comment_id":"71"}` 或 `{"page":1}`|

每次 HTTP 请求使用 20 秒 socket I/O 超时与 1 MiB 完整响应上限，不跟随重定向且无自动写重试；prepare 与 send 各需读取 actor 与目标身份，总耗时可能超过 20 秒。GitLab 支持普通 issue note，成功响应须显式包含布尔型 `system` 与 `internal` 字段，不兼容响应保持 `unknown`。请在自己的测试项目中验证真实服务版本与代理兼容性。意图、attempt、回执与观察均纳入控制面离线备份；正式任务与导出目录须另行保存。本入口仅创建一条中性评论；GitHub 标签见下节，PR/MR 与工单专页按后续切片交付。

## 为已导出的候选追加 GitHub 标签

同一原来源任务导出后，可单独准备追加一个仓库中已存在的标签。先在 GitHub 项目中创建合适的普通标签（如 `candidate-exported`），并确保 tracker 外部 `token_env` 账号具备对应读取与标签写权限。准备阶段仅读取与保存，不发变更请求；凭据存在或 actor 可读不证明具备标签写权限。

```bash
ergora project issue writeback-label-prepare PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA --label-name candidate-exported
# 检查返回的 label_name、native_target、完整 operation 与 intent_sha256，再确认该摘要。
ergora project issue writeback-send PROJECT INTENT_SHA --revision REVISION --confirm
ergora project issue writeback-status PROJECT INTENT_SHA
ergora project issue writeback-observe PROJECT INTENT_SHA
# 下一页显式传入上一页的 page_info.end_cursor；每次只取一页。
ergora project issue writeback-observe PROJECT INTENT_SHA --cursor OPAQUE_CURSOR
```

原 REST 读取将冻结工单 number/native ID、仓库与标签映射为服务端返回的 GraphQL ID；发送仅提交单个 `labelIds` 与原 `labelableId`，不按名称写入、不新建标签、不发送全量标签集，也不移除或替换其他标签。含空格、逗号、引号或 Unicode 的名称原样保存，不拆分也不归一化。GitHub.com 使用同源 `/graphql`，Enterprise REST `/api/v3` 映射至同源 `/api/graphql`；未知路径或不兼容 schema/权限会显式失败，不会退回按名称 REST 写入。该路径推导不代表已测试任意 Enterprise 版本。

每个来源/创建/运行/导出候选只有一个标签追加槽位，首次准备即冻结操作数；以相同名称再次准备返回原意图，更改名称会被拒绝，不能绕过已有 attempt。标签与评论动作各自拥有独立原意图并共享持久生命周期。发送前重新核对原任务/导出、当前 actor、绑定与原生目标；改名、删除重建或绑定变更会拒绝未发送意图。无关 Agent 修订可使用当前修订，保存结果仍核对同一原 attempt 与当前预期修订。预检不是服务端 CAS，读取后目标元数据仍可能变化。

`acknowledged` 要求单次 mutation 返回完整 200、无 GraphQL errors、回显值与原 Issue/仓库匹配、**原响应所选页实际包含原 label ID、名称与所属仓库**，且结果已保存。`clientMutationId` 仅核对回显，并非服务端幂等键。若前 100 项未见目标、data 为空/部分、data 与 errors 并存、响应丢失/截断或保存失败，状态保持 `unknown`；一旦保存 attempt 便不再重发。原响应命中目标即可确认，无需翻完其余标签，但也不证明是本次操作首次添加该标签。

`observe` 通过只读 GraphQL 查询读取当前原 Issue 的一页，`membership_in_page` 仅表示该页内 `present` 或 `not_seen`（未见不代表标签不存在）。即便当前存在唯一匹配、人工移除或查询空页，都不会确认或重发原 attempt。`--comment-id` 与非默认 `--page` 仅适用于评论，标签分页使用不透明 cursor。

HTTP 准备接口为 `POST /api/projects/PROJECT/issue-label-writebacks`，正文在评论准备参数（`revision`/`task_id`/`run_id`/`candidate_sha`）基础上增加 `label_name`。status/send/observe 共用上节 `issue-writebacks/INTENT_SHA` 接口，标签 observe 传 `{}` 或 `{"cursor":"…"}`，继续要求同源与 `X-Ergora-Request: 1`。标签准备与首次发送各自读取 actor 及 issue/repo/label；首次发送后至多一次 mutation；status 离线；observe 读取 actor 并发起一次查询，无后台扫描。单次请求保留 1 MiB 响应上限与 20 秒 socket I/O 超时，不保证总墙钟为 20 秒。

当前明确不支持 GitLab 标签动作（普通工单评论可用）：在缺少完整目标部署/响应合同及作用域重命名并发保证前，不会自动改用 `add_labels`。标签操作可能触发平台事件、通知与外部自动化，不承诺静默；标签既不授予批准权，也不证明远端发布、合并或工单完成。请在测试项目中验证真实服务版本与账号写权限，默认验收仅使用回环夹具。

## 核对候选与当前远端分支

原来源任务导出后，可读取原来源仓库当前的 head 与 base 分支。head 名称固定为原导出分支，base 须显式指定；工具不会从当前默认分支推断原任务基线。

```bash
ergora project issue candidate-observe PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA --base-branch main
```

输出分别列出原导出回执、当前本地引用/完整候选与基线提交，以及远端仓库原生 ID 与两条精确引用。`comparisons` 中的 `local_export_ref_matches_candidate`、`head_matches_candidate` 与 `base_matches_task_base` 对应三项比对。本地分支移动或远端 base 前进时，原回执与冻结基线不变，比对返回 false；本地分支已删时本地比对为 null；远端引用返回 404 时比对为 null 且 `resolution` 为 `not_found_or_not_visible`（404 无法区分不存在与无权限可见，不能据此自动创建）。

本地 Git 读取使用原 Linux/WSL2 正式执行环境，要求 Git 2.43 及以上并强制 `GIT_NO_LAZY_FETCH=1` 与 `GIT_NO_REPLACE_OBJECTS=1`（未知或更旧版本显式拒绝）。原任务、提交、导出记录以及候选/基线提交对象必须依然存在，不能用 `refs/replace` 替换对象通过检查。读取不要求 Temporal 在线；缺失 promisor 对象直接失败，不隐式拉取对象、不更新引用也不释放 claim（原显式导出 fetch 不受这些只读选项影响）。GitHub 通过单数 `git/ref/heads/...` 读取仓库与精确引用；GitLab 先读项目原生 ID，再按数字 ID 读取两条分支（完整编码含斜杠的分支名）。三次平台请求均为 GET、无重定向或重试，单次响应上限 1 MiB、socket I/O 超时 20 秒，不保证总墙钟为 20 秒。原来源绑定变更会被拒绝，无关 Agent 设置可使用当前修订；读取期间项目修订变化会拒绝返回旧选择结果。观察不持久化。

这些是分别采集的当前事实，无法发现两次读取之间的 ABA，也不能证明谁推送、原 attempt 是否成功或执行瞬间 head/base 未变。仓库原生 ID 为当前在原来源命名空间下读到的身份，原工单快照创建时未冻结历史仓库原生 ID，不能排除命名空间删除重用等历史。不会根据本地 origin 或返回 URL 改换目标；仓库响应仅保留必要白名单字段，不返回临时克隆令牌。

等价 HTTP 入口为 `POST /api/projects/PROJECT/candidate-observations`（正文 `revision`/`task_id`/`run_id`/`candidate_sha`/`base_branch`，要求同源与 `X-Ergora-Request: 1`）。此处 POST 仅为本地查询入口，对平台仅发 GET。命令不推送分支、不创建/关联 PR/MR、不写评论/标签，也不批准或合并，`execution_authorized` 与 `proves_original_attempt` 恒为 false。确认当前内容一致后，按项目自身流程发布并人工审查。


## 关联已有 PR/MR 与候选

在项目平台自行创建 PR/MR 后，可将其明确的仓库 PR number 或项目 MR iid 与原任务的完整已导出候选关联。首次关联要求原本地导出引用、远端 head 引用及审查 head 均仍指向该候选，head 名称为原导出分支，base 名称须显式指定。仅支持同一来源仓库/项目，不支持 fork、跨仓库、搜索猜测或任意 URL。沿用上节 Linux/WSL2 Git 检查，不要求 Temporal 在线。

```bash
ergora project issue review-link PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA --base-branch main --review-number 11 --reason '此资源用于审查原候选'
ergora project issue review-link-show PROJECT SAVED_SHA256
```

首次返回的 `record` 包含不可变 `sha256` 与 `scope_sha256`、完整来源/任务/运行/候选/导出身份、当前仓库与审查原生 ID、完整标题与正文、作者/状态/draft 以及每次读取的摘要与时间。保存类型为 `operator_asserted_review_context`，`context_only=true`、`execution_authorized=false`、`proves_original_attempt=false`；既不确认原评论/标签 attempt、不清除 unknown、不授予批准，也不证明该资源由 Ergora 创建。原工单原生 ID 也须与来源快照一致；原快照未冻结历史仓库 ID，无法排除所有命名空间重用情形。

原任务 base、当前远端 base 尖端与 PR 响应 `base.sha` 分开保留。若当前 base 已前进仍允许保存，`base_matches_task_base=false` 不改写原基线。GitLab 的 `diff_refs` 为 null 或空表示版本信息未就绪；非空 `base_sha` 为 merge-base，`start_sha` 为该版 diff 的目标提交，均非当前目标尖端。`diff_version_head_matches_candidate` 单独投影 true/false/null 而不覆盖 MR 的 `sha`。state 与 draft 按观察保存，已关闭或已合并资源仍须满足上述当前引用条件。

一个原候选槽位仅能保存一条审查关联。以相同目标与 base 再次调用返回原 `record`、`already_saved=true`、`fresh_observations=false` 并忽略新理由；入口查到原记录时不重读平台。若两次首次请求并发，后保存者可能已读平台但最终返回先保存的原记录，`fresh_observations=false` 仅描述返回材料，不能证明本次未发生读取。更换编号或 base 会显式冲突而不会覆盖。`review-link-show` 仅需已保存的控制面记录，可完全离线读取（无需 token、原任务文件、Git 或平台仍可见）。该记录纳入统一 schema 2 备份，读取与备份校验同一身份合同；外部执行目录仍需单独备份。

HTTP 保存入口为 `POST /api/projects/PROJECT/candidate-review-links`（正文 `revision`/`task_id`/`run_id`/`candidate_sha`/`base_branch`/`review_number`/`reason`，受同源与 `X-Ergora-Request: 1` 保护）；离线读取为 `GET /api/projects/PROJECT/candidate-review-links/SAVED_SHA256`。常规首次关联向平台发五次有界 GET 且不持 SQLite 写锁，每次上限 1 MiB、20 秒 socket I/O、无重定向或重试；完整规范关联另设 1 MiB 上限，超限拒绝不截断，不保证总墙钟 20 秒。多次读取不构成统一快照或 CAS，无法发现 ABA，平台 GET 也可能计算派生对象。本地保存不触发平台业务变更，不推送也不创建/编辑/合并 PR/MR。来源页支持读取与保存完整工单，候选动作遵循[项目工单来源](issues.md#项目工单来源)。
