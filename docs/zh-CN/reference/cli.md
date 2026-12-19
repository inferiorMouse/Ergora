# CLI 命令参考

[English](../../reference/cli.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

可通过安装版本的解析器查看具体操作，例如 `ergora run start --help`。

## 1. 全局参数与输出契约

每次调用 `ergora` 均可在子命令之前传入以下顶层参数：

```bash
ergora --help
```

- `--version`：打印当前已安装包版本（`0.2.0`）并以退出码 `0` 结束。
- `--home HOME`：仅为本次命令覆盖 `ERGORA_HOME`（默认 `~/.local/share/ergora`）。

使用 `ergora --help` 查看命令列表，再查看所选分组的帮助。

输出与退出码规则：

1. **非 TTY 洁净输出**：当标准输出不是 TTY 时，`ergora` 输出零条 ANSI 转义序列。
2. **结构化 JSON 回执**：面向机器解析的命令向 stdout 输出一个 JSON 值，并将诊断信息写入 stderr。
3. **显式退出码**：
   - `0`：命令执行完成（注意 `ergora workflow plumbing graph leaf` 等只读回查命令即使在被检查的历史运行为 `run.status: "failed"` 时仍返回 `0`）。
   - `2`：用法错误、非 TTY 下直接运行无参数的 `ergora` 或静态校验不通过。
   - 非零（`1` 或特定错误码）：运行时故障、准入拒绝、摘要不匹配或模型调用失败。

## 2. 安装校验、状态与诊断

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora doctor` | 检查安装、可选依赖、当前项目、近期 Agent 运行与主题 | `--json` |
| `ergora ui resume` | 列出指定项目的近期交互会话 | `--project`、`--json` |
| `ergora tools list` | 列出内置 Agent 与支撑组件定义 | — |
| `ergora tools profiles` | 查看安装配置档配方（`control`、`development`、`research`） | — |
| `ergora doctor --project PROJECT` | 加查工具就绪状态。显式指定 `--probe` 才会主动探测，不调用模型。 | `--probe`、`--timeout 5`、`--json` |
| `ergora ops github` | 读取 GitHub 仓库、Issue、Pull Request 或精确分支引用 | 在所选操作中指定 `--repo` |
| `ergora ops cluster` | 查询集群作业、资源释放和容量 | `list`、`probe`、`job-release`、`quota` |
| `ergora ops state info` | 在不修改状态前提下查看数据库结构版本（`2`） | — |
| `ergora ops state backup` | 对 `$ERGORA_HOME` 执行停写后的离线可校验备份 | `--offline` |
| `ergora ops state verify-backup` | 校验离线备份目录的摘要与结构完整性 | 备份路径 |
| `ergora ops state restore` | 将已校验备份恢复到空的原始 `$ERGORA_HOME` | `--offline` |
| `ergora ops state recovery-scope` | 查看某项开发任务的完整恢复范围 | `--task`、`--expected` |

参阅[备份与恢复](../operations/backup-recovery.md)。

### 诊断与修复

`ergora doctor --project PROJECT --json` 基于有效绑定展示安装、版本、认证、连通性、任务前置条件与修复指引，并附带项目修订与配置摘要。默认仅做本地安装检查，不连接外部服务也不调用模型。`ergora doctor --project PROJECT --probe --timeout 5` 主动探测原生 CLI 版本、Codex 凭据状态及 ReMe TCP 可达性；`--timeout` 为全部主动探测共享的 1–30 秒预算，本地安装检查与进程清理另计。工具绑定页面提供相同主动探测入口，API 为 `POST /api/projects/PROJECT/doctor`（请求体 `{"timeout":5}`，保留本地写请求头 `X-Ergora-Request: 1`）。

`credentials_present` 仅表示 CLI/环境中存在凭据，不证明账号、额度或模型可用；`tcp_reachable` 仅证明传输可达，不证明服务协议、授权、命名空间或 Worker 就绪。`not_checked`、`not_confirmed`、超时与预算耗尽均不得视作通过。doctor 不会执行自定义命令；Claude/mini/Forge 的认证与真实任务仍需按修复指引显式验收，且 Forge 版本须匹配固定提交。`task_availability: available` 仅表示 SQLite/手动操作等本地前置条件可用，不等于正式六阶段验收。原始探测输出既不返回也不持久化，仅返回版本号或状态。

## 3. 交互界面、TUI 与主题

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora ui web` | 在回环地址（`127.0.0.1`）启动本地 Obsidian 暗色 Web 控制台 | `--port` |
| `ergora ui terminal` | 启动内联流式终端交互界面 | `--project`、`-p`、`-c`、`-r`、`--mode`、`--model`、`--goal`、`--yes`、`--banner`、`--allow-shell` |
| `ergora ui keymap` | 查看、覆盖或重置 `keybindings.json` 中的快捷键 | `--set`、`--reset`、`--json` |
| `ergora ui theme show` | 查看 Obsidian 色板与品牌元数据 | `--json` |
| `ergora ui theme banner` | 显示纯文本标识 | `--json` |

交互用法请参阅 [交互式 TUI、控制台快捷键与主题](../operations/tui-and-themes.md)。

## 4. 项目与工单

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora project add` | 将本地 Git 仓库注册为 Ergora 项目 | `--repo` |
| `ergora project list` | 列出项目 | — |
| `ergora project show PROJECT` | 默认返回保存的配置 `raw` 和生效的绑定 `effective`。可单独输出其中一份文档。代理凭证始终脱敏。 | `--raw` 或 `--effective` |
| `ergora project bind` | 为指定项目修订号保存类型化工具或工单来源绑定 | `--binding`、`--revision` |
| `ergora project role-bindings` | 查看项目逐角色后端、模型与推理强度矩阵 | `--template` 或 `--preset` |
| `ergora project bind-roles` | 按修订号与预览摘要原子预览或应用多角色绑定 | `--bindings-file`、`--template` 或 `--preset`、`--set`、`--tool-model`、`--tool-effort`、`--revision`、`--dry-run`、`--preview-sha256` |
| `ergora project issue show` | 以只读上下文方式读取单条 GitHub 或 GitLab 工单 | 项目 ID、工单编号 |
| `ergora project issue capture` | 保存一条不可变的内容寻址工单快照 | `--revision` |
| `ergora project issue snapshots` | 分页查看已保存的快照 | `--limit`, `--after` |
| `ergora project issue snapshot` | 读取已保存快照 | PROJECT SHA256 |
| `ergora project issue link-task` | 将快照关联到任务 | `--creation-sha256`, `--revision`, `--reason` |
| `ergora project issue links` | 分页读取已存关联 | `--snapshot`, `--task`, `--limit`, `--after` |

详见 [注册项目](../projects/registration.md) 与 [项目工单](../projects/issues.md)。

## 5. 模板、工作流与组合

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora run` | 管理自动驾驶运行与人工检查点 | `start`、`advance`、`status`、`list`、`show`、`events`、`decide`、`pause`、`stop`、`resolve`、`profile`、`distill`、`init`、`checkpoint`、`note`、`chat`、`handoff` |
| `ergora run init` | 将起始 YAML 写到标准输出或新文件 | `--workflow PRESET`、`--out FILE` |
| `ergora run list` | 列出运行记录 | `--project PROJECT` |
| `ergora run show RUN_ID` | 读取核验后的运行记录，输出 JSON | — |
| `ergora run status RUN_ID` | 查看当前决策、交接和近期事件 | `--events`、`--format human` |
| `ergora run pause RUN_ID` | 设置人工检查点，保留正在执行的任务 | `--format human` |
| `ergora run resolve OP_ID` | 核实并处理原外部作业或 Agent 等待 | `--attach`、`--confirm-absent`、`--abandon`、`--complete` |
| `ergora run decide` | 最终批准时记录有证据的裁决 | `--adjudicate` JSON、`--adjudicate-file` FILE |
| `ergora workflow` | 管理工作流与 Agent 定义 | `presets`、`install-preset`、`list`、`show`、`preview`、`agents`、`import`、`export` |
| `ergora workflow plumbing` | 校验包、冻结清单并运行独立图 | `check`、`file`、`prepare`、`prepare-manifest`、`show-manifest`、`run`、`graph` |
| `ergora workflow agents list` | 列出已保存的 Agent 定义 | `--role`、`--specialty` |
| `ergora workflow presets` | 列出内置工作流预设 | 用 `--skills` 为每个预设列出完整共享技能 ID |
| `ergora workflow plumbing lock` | 为随包预设或已安装工作流写入精确的包摘要与授权 | `--preset PRESET` 或 `ID VERSION --grant FILE`，`-o LOCKFILE` |
| `ergora workflow plumbing sync` | 核验锁文件并离线安装缺少的包 | `LOCKFILE`、`--source MANIFEST_DIR_OR_ZIP`，`--check` 仅核验 |
| `ergora workflow install-preset` | 导入预设工作流及其版本化专家 Agent | 预设 ID |
| `ergora workflow list` | 列出工作流定义 | — |
| `ergora workflow show` | 查看一个版本 | `--material` |
| `ergora workflow preview` | 在授权上限下展开图结构与权限（输出 `preview_sha256`） | `--grant`、`--admission` |
| `ergora workflow plumbing freeze-manifest` | 基于 `--preview-sha256` 冻结不可变静态清单 | `--grant`、`--preview-sha256` |
| `ergora workflow plumbing verify-manifest` | 离线校验冻结清单的内容摘要 | 清单路径 |
| `ergora workflow plumbing prepare-from-manifest` | 为单个专家叶节点装配输入包与摘要 | `--task FILE`、`--directory`、`--max-prompt-bytes` |
| `ergora workflow plumbing verify-input` | 离线校验已装配的叶节点输入包 | 输入目录 |
| `ergora workflow plumbing check-input` | 对项目与叶节点输入执行静态准入检查 | `--input-digest`、`--mode`、`--backend`、`--model`、`--effort`、`--use-project-bindings`、`--allow-provider-switch`、`--backend-reason`、`--codex-config` |
| `ergora workflow plumbing run-input` | 在严格只读策略下调用单个已准入叶节点 | `--input-digest`、`--mode`、`--backend`、`--model`、`--effort`、`--use-project-bindings`、`--allow-provider-switch`、`--backend-reason`、`--codex-config`、`--inactivity-timeout`、`--timeout` |
| `ergora workflow plumbing graph leaf` | 按运行 ID 离线核查原始输入、提示词与结果回执 | `--max-result-bytes` |
| `ergora workflow plumbing revise` | 检查或发布修订 | `--base-digest`, `--document`, `--check`, `--impact` |
| `ergora workflow plumbing plan-revisions` | 查看修订计划 | SELECTION |

Autopilot 的 `start`、`advance`、`status` 与 `decide` 默认输出 JSON。在 JSON 模式下可用 `--compact` 省略大段内联文本，也可用 `--format human` 查看摘要。`stop` 与各个 `handoff` 子命令也接受 `--format json` 和 `--format human`。`chat` 默认输出便于阅读的文本，使用 `--format json` 可取得结构化回复。

详见 [新手入门指南](../getting-started.md) 与 [单叶调用与回查](../definitions/workflows/leaf-calls.md)。

## 6. 图、作业与固定检查

使用 `ergora workflow plumbing run` 或 `ergora run start` 分派图，两者共用有界执行内核。作业节点通过工作流请求选择获准的 `local` 或 `k8s` 运行器。Autopilot 状态提供资源测量。[回执字段](contracts.md)

| 命令分组 | 主要子命令 | 用途 |
|---|---|---|
| `ergora workflow plumbing candidate-check` | `authorize`, `status`, `stop`, `worker` | 授权已导出候选的固定检查、读取原始回执或停止原始作业。 |
| `ergora workflow plumbing agent` | `run`、`sessions`、`session`、`continuation-receipt`、`continue`、`stop`、`runs`、`output` | 按项目绑定调用后端（`--prompt FILE`），查看 Agent 运行与会话 |
| `ergora tools native forgekernel --help` | `plan`、`prepare`、`list`、`run`、`status` | 运行有界本地内核优化活动（`ForgeKernel`） |
| `ergora ops gpu-pool` | `inspect`、`request`、`cancel`、`release`、`reconcile`、`close` | 管理带子进程收割保护的显式本地 GPU 租约 |

[登记候选检查](../development/run-and-recover.md)

## 7. 审查、交接、记忆、Skill 与研究

| 命令分组 | 主要子命令 | 用途 |
|---|---|---|
| `ergora review` | `prepare`、`plan`、`bundle-slices`、`compaction-index`、`repo-health`、`collect`、`import-preflight`、`hotspots`、`inspect`、`report`、`manual` | 预检（`preflight`）用 `import-preflight` 导入已有报告，汇总（`aggregate`）用 `report` 读取原始评审结果。 |
| `ergora review inspect DIR` | `--sha256`、`--full` | 离线核验本地材料包或外部来源包。可指定最外层摘要，用 `--full` 输出完整材料。 |
| `ergora review manual` | `prepare-input`、`verify-input`、`run-input`、`prepare-graph-task`、`prepare-finding` | 将单叶评审输入绑定到已核验的来源，并准备问题验证。 |
| `ergora review prepare PROJECT_DIR` | `--from-plan DIR --slice s0001 [--plan-sha256 SHA256] --requirements FILE --directory NEW_DIR` | 核对计划和本地提交，冻结指定分片并附上跨分片索引。 |
| `ergora review bundle-slices` | `--plan DIR --slice-result FILE --output NEW_DIR` | 每个结果重复一次 `--slice-result`。查看缺失分片并交给 [`ergora-subsystem-audit`](../review/materials.md#跨分片审查) 独立复核。 |
| `ergora workflow plumbing handoff` | `verify`、`read` | 按 SHA-256 校验并读取结构化交接包 |
| `ergora workflow plumbing retrospective` | `prepare`、`prepare-memory`、`prepare-workflow`、`prepare-document`、`check*`、`export*`、`apply-document` | 将经核验的结论转化为来源绑定的 Skill、记忆、工作流或文档候选 |
| `ergora workflow plumbing retrospective observe` | `PROJECT --run ID --snapshot DIGEST --suite FILE --endpoint URL --wall-share FRACTION --cost-share FRACTION` | 在指定预算内根据已完成的运行生成一项提案。 |
| `ergora workflow plumbing retrospective verify` | `PROJECT --proposal DIGEST --suite FILE --expected-best DIGEST` | 回放两个不可变工作流并记录选择结果。[观察与回放](../improvement/retrospectives.md) |
| `ergora project memory` | `list`、`catalog`、`search`、`save`、`history`、`delete`、`restore`、`sync`、`shared` | 在 SQLite 或可选 ReMe HTTP 中存取与检索项目记忆 |
| `ergora project skill` | `import`、`list`、`export`、`adopt`、`rollback` | 管理版本化 Skill 并列出内置共享 Skill ID |
| `ergora workflow plumbing evaluation` | `register`、`run`、`list`、`show`、`compare` | 运行配对评测套件并对比候选指标 |
| `ergora project research` | `run`、`query`、`list`、`show`、`cancel`、`proposal`、`review` | 采集显式 URL 的有界资料快照并评审研究提案 |

详见 [审查材料包](../review/materials.md) 与 [改进工作流](../improvement/workflow.md)。

## 8. 只读实验报告

| 命令 | 查看内容 |
|---|---|
| `ergora exp telemetry` | 按工作流和输入规模比较完成率、耗时、令牌用量和重试次数。 |
| `ergora exp audit` | 查找集中出现的工具错误、已完成运行中的权限拒绝、未观察到使用记录的授权和不完整的回执。 |
| `ergora exp trajectories` | 按运行 ID 查看状态、轮次、重试次数和审查结果，包括成功的运行。 |

三个命令都只读取已有状态，不启动任务，也不改变权限。先用 `--project PROJECT` 和 `--workflow ID` 筛选，再按最近更新时间选取运行记录。用 `--window N` 或其别名 `--limit N` 指定运行次数（1–1000，默认 50）。默认输出 YAML，脚本可用 `--json`。

```bash
ergora exp telemetry --project demo --workflow ergora-dev-loop --window 30
ergora exp audit --project demo --limit 10
ergora exp trajectories --project demo --window 5 --json
```

缺失的测量值显示为 `null`。分支未执行或回执不完整都可能导致授权缺少使用记录。如果报告显示 `truncated: true`，请缩小查询范围。

## 9. 实验反馈与核验

用稳定的 `kind` 和 `id` 选择目标。支持 `workflow`、`agent`、`skill` 和 `file`。资源包的原始树摘要须来自已准入的运行证据。将目录传给 `exp verify`，用多个 `--dep DIR` 提供尚未安装的依赖。每个阶段使用全新副本、`ERGORA_VERIFY_DEPS_DIR` 下的精确依赖和可写输出目录。签名清单保留空目录和可执行位。核验要求 Linux Landlock，核验程序应独立可信。批准和回退只更新本地托管记录。选择新定义前请查看返回的启用说明。

`exp assess` 核验实际调度与交付情况。声明的摘要和未读取的索引技能都不能证明使用。宿主代码需要运行时证据。等待人工批准的正常生产流程计入待定。生产者耗尽轮次后仍有必要评审异议，可能意味着未收敛。纯评审提出异议也可能是成功的结果。

对已核验的批准结果，可用 `ergora exp feedback RUN --project PROJECT --kind false_approval --defect-class missing_check --leaf root/audit --evidence-file regression.txt --summary "已复现回归"` 提交反馈。也可用 `--evidence-run RUN` 指定另一次已结算的运行，或用 `--evidence-commit SHA` 指定项目已有提交。操作者提供归因，宿主核验来源、结论和快照。两个不同运行可证明问题复现。补充证据或推进检查点后应重新检查。

`exp assess` 核实所选叶节点实际使用了候选后，即使目标故障发生在另一个叶节点，也会按同一故障族统计复发。例如，对 `root/write` 的改动可以针对 `root/audit` 的故障。其他叶节点的无关故障仍排除在外。等待验收时已核实的复发计入复发次数，等待本身不计为完成。若启动前耗尽运行时间预算，暂停期间和中止后，已完成的同级节点仍计入评估。经核实的预留前失败不产生尝试记录，已预留但未启动的尝试不计入使用次数。

追加备注、未解除暂停的检查点修改和宿主检查回执都保留原反馈。目标运行或证据运行因重试、进入新轮次或执行决策而推进后，旧反馈失效。此时可为同一观察提交新证据。只追加的反馈记录按全部存储行数计算上限。重复提交时会重新核验已存证据。用 Git 提交作为证据时，必须按项目仓库的哈希格式提供完整的小写对象 ID。

`exp verify` 在写入回放数据前检查依赖、原始摘要和回执大小。依赖包内的文件损坏时，`exp receipt` 和 `exp adopt --approve` 都会拒绝请求，修订号和选择保持不变。恢复原始字节后可继续使用同一份签名回执。项目技能与嵌入技能摘要相同时，需要修订父定义。导入项目技能时，源目录名必须与技能名一致。

用 `ergora exp verify --id "$id" --expected-revision "$revision" --verifier check.py --before incumbent.py --after candidate.py --delta-cost 0 --reported-cost-complete --out receipt.json` 保存签名回执。示例假定成本核算完整且增量为零。核验程序接收冻结文件路径以及 `replay` 或 `control`。复现原故障时应无诊断输出并返回 1，两次候选检查均应返回 0。宿主在本地保存制品和签名回执。Python 隔离模式和进程清理不提供操作系统沙箱。应保护状态目录，并由候选作者之外的人员管理核验程序。

核验输出包含判定结果的签名 JSON。若待采纳的回执丢失，用 `ergora exp decisions` 查出当前修订号，再运行 `ergora exp receipt --id "$id" --expected-revision "$revision" --out receipt.json`。命令会保留已有的不同内容文件。

## 项目原生会话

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
