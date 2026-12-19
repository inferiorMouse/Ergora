# 检查与控制已登记服务

[English](../../operations/services.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 诊断与修复

`ergora doctor --project PROJECT --json` 基于有效绑定展示安装、版本、认证、连通性、任务前置条件与修复指引，并附带项目修订与配置摘要。默认仅做本地安装检查，不连接外部服务也不调用模型。`ergora doctor --project PROJECT --probe --timeout 5` 主动探测原生 CLI 版本、Codex 凭据状态及 ReMe TCP 可达性；`--timeout` 为全部主动探测共享的 1–30 秒预算，本地安装检查与进程清理另计。工具绑定页面提供相同主动探测入口，API 为 `POST /api/projects/PROJECT/doctor`（请求体 `{"timeout":5}`，保留本地写请求头 `X-Ergora-Request: 1`）。

`credentials_present` 仅表示 CLI/环境中存在凭据，不证明账号、额度或模型可用；`tcp_reachable` 仅证明传输可达，不证明服务协议、授权、命名空间或 Worker 就绪。`not_checked`、`not_confirmed`、超时与预算耗尽均不得视作通过。doctor 不会执行自定义命令；Claude/mini/Forge 的认证与真实任务仍需按修复指引显式验收，且 Forge 版本须匹配固定提交。`task_availability: available` 仅表示 SQLite/手动操作等本地前置条件可用，不等于正式六阶段验收。原始探测输出既不返回也不持久化，仅返回版本号或状态。

## 服务停止后读取记录

可离线核验已保存的交接包。如需在线读取图历史，在读取器环境中运行 `python -m pip install temporalio==1.34.0` 安装 SDK，并连接原 Temporal 服务。确认应答丢失后，先按原操作标识核对记录。

## 显式服务管理

在 Linux/WSL2 上选择已登记的服务，使用 `ergora project show PROJECT --raw` 返回的当前修订。服务栈归属已登记的执行目录。

```bash
ergora ops services status my-project
ergora ops services start my-project temporal candidate-check-worker --revision 1 --timeout 30
ergora ops services logs my-project candidate-check-worker --bytes 8192
ergora ops services stop my-project candidate-check-worker temporal --revision 1 --confirm --timeout 30
ergora ops services shutdown my-project --revision 1 --confirm --timeout 30
```

可按名称启动 `temporal`、`mlflow` 或 `candidate-check-worker`。各服务使用已登记的执行目录。

首次启动会在执行状态目录下创建 `ergora-services/`，记录控制目录归属、独立 socket 与配置，复制原 Supervisor 程序定义并关闭全部 autostart，原 ini 保持不变。若原 Supervisor socket 已存在则拒绝接管：先用原 `agentflow services stop` 停止并核查原栈后再切入新入口；陈旧 socket/PID 同样须先对账。登记投影漂移或控制目录归属冲突会显式失败；若新 Supervisor 守护进程的临时 Unix socket 路径余量不足以容纳 PID 后缀，请选用更短的持久执行状态目录。软件升级前先 shutdown 受管栈，升级后再以原参数显式重启。

原生日志默认字节窗口为 8,192，可选 4–65,536 字节（至少容纳一个 UTF-8 字符），使用返回的 `next_offset` 作为下次 `--offset`。`overflow` 表示中间内容超出窗口；`rotated` 表示当前文件短于游标且窗口已重置，须结合原日志核对。通过 Supervisor 查询实际日志路径后仅对普通文件执行有界读取，不会整体载入大文件。`limit` 约束原始读取字节，文本/JSON 输出可能因替换字符或转义略增；保留合法 UTF-8 边界，不完整后缀的 `pending_bytes` 暂不计入 `next_offset`（后续字节到达后沿原游标续读），非法字节显示替换字符。

同源 API：`GET /api/projects/ID/services`；同路径 `POST` 正文为 `{"action":"start","names":["temporal"],"revision":1,"timeout":30}`（stop 加 `"confirm":true`，shutdown 传空 `names`），变更保留 `X-Ergora-Request: 1`。`GET /api/projects/ID/services/NAME/logs?limit=8192&offset=0&stderr=false` 返回有界文本与游标。原生 Windows 支持控制台，本地 Supervisor 管理需 WSL2/Linux。

等价的项目与 Agent CLI 命令：

```bash
ergora project add my-project --repo "$HOME/projects/my-project"
ergora project show my-project --raw
ergora tools list
ergora doctor --project my-project --json
# JSON 示例：{"tool":"codex","model":"YOUR_MODEL_ID"}
ergora project bind my-project reviewer --binding reviewer.json --revision CURRENT_REVISION
ergora workflow plumbing agent run my-project reviewer --prompt review-request.md --timeout 300
ergora workflow plumbing agent runs my-project
ergora workflow plumbing agent output my-project RUN_ID
```

### 项目原生会话

如需保持普通原生开发对话，在项目总览打开“项目会话 / 运行 Agent”，选择历史会话并输入下一条 prompt。视图展示原角色、仓库、后端、沙箱、模型与续接可用性。新建会话一次性选定角色、可选模板产物、Skill、记忆查询与可信原生配置，后续轮次沿用冻结设置与材料。此路径保留该角色的原生工作区权限，不创建正式任务或候选批准。持久接口在 Linux/WSL2 上选用 Codex，不支持的配置会显式失败；实际原生执行与恢复须随所选 CLI 与 provider 另行验证。

```bash
ergora workflow plumbing agent run my-project implementer --prompt develop.md --session-intent BIRTH_INTENT --revision CURRENT_REVISION --codex-config native.toml
ergora workflow plumbing agent sessions my-project
ergora workflow plumbing agent sessions my-project --intent BIRTH_INTENT
ergora workflow plumbing agent session my-project SESSION_ID
ergora workflow plumbing agent continue my-project SESSION_ID --parent LATEST_RUN_ID --prompt next.md --revision CURRENT_REVISION --intent TURN_INTENT
ergora workflow plumbing agent continuation-receipt my-project SESSION_ID --parent LATEST_RUN_ID --intent TURN_INTENT
ergora workflow plumbing agent stop my-project SESSION_ID --run EXACT_RUN_ID --intent STOP_INTENT
```

为每次显式操作选用稳定唯一的 intent。列表与详情分页支持 `--after` 与 `--limit`，须手动沿 `next_after` 翻页。回复丢失后保留原 intent，先核查精确原会话/轮次再提交新工作。`ergora workflow plumbing agent sessions --intent` 观察原出生 intent 而不调用 Agent。控制台将未决请求暂存于当前标签页会话存储并提供“检查原操作”，绝不自动重发。`stop_requested`、通知投递与已确认进程清理是独立事实。仅当领域层报告 `can_continue` 时才可续接，配置漂移或清理证据缺失会显式阻塞。常规源码与 HEAD 编辑属于正常开发行为。

当所选父轮次仍占用会话槽位时，可用 `ergora workflow plumbing agent continue --wait-for-slot --timeout SECONDS` 在前台等待，等待与新轮次共享超时。命令在入口处及取得槽位后都会对账已预留的 intent。新轮次须提供当前项目修订。原会话在无关绑定更新时保持冻结上下文；若其角色绑定、项目登记或更正建议策略发生实质变化（即使随后改回），则必须新建会话。每个准入轮次都会记录所选项目修订。等待期间保持调用进程存活，并用精确续接回执对账中断调用或检查并发预留。

对续接轮次，回执命令与控制台按 session、parent 与 intent 读取精确原轮次：`dispatch` 为 `unrecorded` 表示请求包与预留均不可见，`reserved` 表示存在原预留，`attempted` 表示存在原派发尝试，`accepted` 表示监督进程已接受请求（进程退出后仍可读）。缺失或损坏的派发证据报告 `incomplete` 并附原因；存在原请求包但无已核验预留时报告 `incomplete` 且 `run: null`，控制台保持该 intent 待决并在部分证据存在期间拒绝再次提交。已记录的 `run` 独立报告运行中/终态或未知结果。`unrecorded` 可能与原请求竞态，应保留原 intent 再次观察。只读接口为 `GET /api/projects/ID/agent-sessions/SESSION_ID/continuations/TURN_INTENT?parent_run_id=LATEST_RUN_ID`。

在 Linux/WSL2 上同一回执还单独报告 `native_start`：本地子进程成功启动时会记录原不可变请求与所有者，`running` 表示读回时原子进程仍存活，`started` 保留已校验的历史启动证据，`unrecorded` 表示无保存的启动回执（含历史轮次）；损坏或失败的回执报告 `incomplete`，而原 dispatch 与 outcome 仍可独立读取。证据发布与原生清理分离运行，共享原停止信号与截止时间；这些字段针对本地原生 Agent 进程。

等价 HTTP 操作为 `GET /api/projects/ID/agent-sessions`（可选 `intent_id`/`after`/`limit`）、`GET /api/projects/ID/agent-sessions/SESSION_ID` 及 `POST .../continue` 或 `.../stop`。continue 请求体仅含 `parent_run_id`、`prompt`、`expected_revision`、`intent_id` 与可选 `timeout`；stop 请求体含 `run_id` 与 `intent_id`。启动持久会话复用 `POST .../agent-runs` 并传 `session_intent`、`expected_revision` 与一次性 `codex_config` 来源。变更保留同源与 `X-Ergora-Request: 1` 合同；既有单次运行/输出历史保持可读。

如需在 Linux/WSL2 上向新建纯文本审查会话交付一次固定检查结果，选择带只读沙箱的 `codex` 审查者绑定，以及可报告版本号且支持 App Server 的 Codex CLI，在 `--codex-config` 中固定授权 provider（`wire_api = "responses"` 且 `requires_openai_auth = false`）。App Server 在全新私有原生主目录启动，通过所选 provider 的环境变量引用接收凭据；内置验证使用受控本地回环 provider。

在同一控制目录下，从 `ergora workflow plumbing candidate-check status PROJECT OPERATION_ID` 保存恰好包含 `operation_id`、`request_file_sha256`、`job_sha256` 与 `candidate_sha` 的 JSON 定位器。会话创建前，Ergora 核验原作业仍处于 `queued` 或 `attempted` 且无 STOP 围栏；其通过结果与已确认清理可向原活跃线程与轮次送达一次通知，受会话原截止时间与 STOP 围栏约束，原作业保留其自身执行器与 STOP。见[登记候选检查](../development/run-and-recover.md)。

```bash
ergora workflow plumbing agent run PROJECT reviewer --prompt FILE --session-intent INTENT \
  --revision REV --codex-config FILE --active-fixed-check LOCATOR
```

使用 `ergora workflow plumbing agent sessions PROJECT --intent INTENT` 定位原会话，用 `ergora workflow plumbing agent session PROJECT SESSION_ID` 读取原轮次的 `active_fixed_check`。`status: delivered` 伴随 `native_item_id` 会对照冻结线程、轮次、客户端 ID 与载荷核验原生条目；`rpc_acknowledged: true` 仍可能伴随 `status: unresolved`，遇未决通知应保留原 intent 并重读该轮次，二次提交无法重复发送同一尝试通知。在另一 shell 停止活跃轮次可使用 `ergora workflow plumbing agent stop PROJECT SESSION_ID --run EXACT_RUN_ID --intent STOP_INTENT`。

新建且符合条件的纯文本原生会话默认开启可复用更正建议。控制台展示项目生效偏好（默认或显式设置）及每轮实际可用性或不支持原因。建议基于项目现有 `AGENTS.md` 与原模型轮次；模板与六阶段输出保留各自合同并走[手工文档更正流程](../improvement/retrospectives.md)。原生工作区权限依然适用，该特性不隔离任意文件写入，也不授予其他文档变更批准。

如需为新会话关闭该功能，可在会话控制台保存偏好或运行：

```bash
ergora project show --effective my-project
ergora project correction-suggestions my-project --enabled false --revision CURRENT_REVISION
```

修改偏好会递增项目修订并使原原生会话权威失效；重新载入项目并开启新会话后生效。`PUT /api/projects/ID/correction-suggestions` 仅接收 `enabled`（JSON 布尔值）与 `revision`（当前整数修订）；有效配置报告 `correction_suggestions.enabled` 与 `correction_suggestions.source`（`default` 或 `project`）。

当原回复包含有效建议时，控制台立即展示项目、来源、目标、经验教训、适用性、完整变更前后正文、完整 diff 与精确范围。**应用精确项目变更**提交对该预览的一次显式确认；**仅本次任务使用 / 忽略**撤回建议而不改目标文件。模型的同意文本不能替代操作员决定。缺失、格式错误、陈旧或不支持的建议会展示实际原因且不发起任何后续模型调用。

`GET /api/projects/ID/document-corrections/PROPOSAL_ID` 只读轻量原状态与候选摘要（不含预览正文）；`GET .../preview?candidate_digest=SHA256` 仅在摘要匹配时返回封存预览。已完成的原生 POST 响应已含完整预览；打开历史轮次会按项目、控制目录、选择代次与候选摘要自动拉取一次，后续状态读取复用不可变正文并独立刷新当前可用性与决定状态。正文缓存永不授予应用权。

`POST .../apply` 仅接受 `revision`、`candidate_digest`、`base_sha256`、`scope_sha256` 与 JSON 布尔值 `confirm`，由宿主机解析并校验原预览；`POST .../withdraw` 仅接受非空 `reason`。决定回复丢失后保留提案 ID 并读取轻量原状态，控制台在当前标签页保留待决状态并禁用重发。GET、刷新与状态读取永不准备提案、调用模型、应用变更或修复未知结果。

页面与 CLI 共用持久项目状态。修订冲突后先刷新，批准前核对原 Agent 运行与证据。

## 登录本地控制台

`ergora ui web` 会显示所选控制目录中登录令牌文件的路径。在运行服务的机器上读取令牌，将其填入 `http://127.0.0.1:8977/?token=TOKEN` 并打开，浏览器取得会话 Cookie 后即跳转至普通控制台地址。API 客户端通过 `Authorization: Bearer TOKEN` 请求头发送令牌。

## 远程访问、恢复与维护

服务仅监听本地回环地址；从其他机器访问请使用 SSH 端口转发并在转发地址登录：

```bash
ssh -L 8977:127.0.0.1:8977 user@server
```

本地接口强制校验同源、自定义请求头与 `Host`，以当前用户权限操作可信项目。团队身份认证、公网托管与逐 Agent 操作系统隔离须单独集成。若容器不支持 namespace 沙箱，应用绝不会为求调用成功而自动关闭 Agent 沙箱。

应用在前台运行。在 Linux/WSL2 上可用 Supervisor 管理 `ergora ui web`；原生 Windows 在前台终端启动。安装不会自动执行后台任务、调用模型或启动研究。停止写入后请备份完整 `ERGORA_HOME` 与业务 Git 仓库，恢复时核对实际仓库路径与工具登录。删除记忆不会清除独立备份或历史归档的调用输入。

在另一台机器开发或续接时，先阅读[当前计划](../PLAN.md)，再检查分支、`git status` 与近期提交。默认测试不调用付费模型，外部服务与 GPU 结果验收独立记录。

继续阅读：[备份与恢复本地任务栈](backup-recovery.md) · [提交、观察与恢复开发任务](../development/run-and-recover.md)。
