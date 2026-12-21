# CLI 命令参考

[English](../../reference/cli.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

可通过安装版本的解析器查看具体操作，例如 `ergora run start --help`。

| 分组 | 从这里开始 |
|---|---|
| `ergora run` | [启动、暂停、决策或恢复](../operations/autopilot.md) |
| `ergora review` | [准备并检查精确的审查材料](../review/materials.md) |
| `ergora project` | [登记、配置或恢复发布](../projects/registration.md) |
| `ergora workflow` | [查找预设、导入定义并预览](../definitions/workflows/compose.md)。单步操作使用 `ergora workflow plumbing`。 |
| `ergora tools` | 用 `list` 和 `show` 检查组件，用 `profiles` 查看安装方案 |
| `ergora ui` | 打开[控制台](../operations/console.md)或[终端](../operations/tui-and-themes.md) |
| `ergora ops` | 检查状态、资源和 GitHub，或[恢复备份](../operations/backup-recovery.md) |
| `ergora exp` | [观察运行并核验改进](../improvement/workflow.md) |
| `ergora session` | [按运行 ID 投影当前围栏、待审批门禁与安全下一步命令](../operations/autopilot.md#3-查看状态实时流式进度决策调整检查点与停止) |
| `ergora doctor` | [检查本地前提条件或显式启用有界探测](#诊断与修复) |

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
2. **结构化 JSON 回执**：JSON 命令向 stdout 输出回执，向 stderr 输出诊断信息。部分报告默认使用 YAML，支持时可用 `--json` 切换。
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
| `ergora ops aggregate-evidence` | 汇总归档证据 | `--archive-dir`、`--out-dir` |
| `ergora ops github` | 只读访问 GitHub | `diagnostics`、`repo`、`issue`、`pr`、`refs` |
| `ergora ops cluster` | 查询集群作业、资源释放和容量 | `list`、`probe`、`job-release`、`quota` |
| `ergora ops state info` | 检查数据库版本，不执行迁移 | 结果含 `supported` 和 `upgrade_required` |
| `ergora ops state backup` | 对 `$ERGORA_HOME` 执行停写后的离线可校验备份 | `--offline` |
| `ergora ops state verify-backup` | 校验离线备份目录的摘要与结构完整性 | 备份路径 |
| `ergora ops state restore` | 先移走原主目录，再按原路径恢复。目标路径不能已存在，空目录也不行。 | `--offline` |
| `ergora ops state recovery-scope` | 查看某项开发任务的完整恢复范围 | `--task`、`--expected` |

`ergora ops state info` 分别报告数据库实际版本 `database_schema_version` 与安装版本支持的 `current_schema_version`（3）。通过校验的 schema 2 支持检查和离线备份。正常可写打开前先停止写入，按[迁移与回滚](../architecture/state-migrations.md)操作。升级要求两张退役表均为空。

参阅[备份与恢复](../operations/backup-recovery.md)。

### 诊断与修复

`ergora doctor --project PROJECT --json` 基于有效绑定展示安装、版本、认证、连通性、任务前置条件与修复指引，并附带项目修订与配置摘要。默认仅做本地安装检查，不连接外部服务也不调用模型。`ergora doctor --project PROJECT --probe --timeout 5` 主动探测原生 CLI 版本、Codex 凭据状态及 搜索端点的 TCP 可达性；`--timeout` 为全部主动探测共享的 1–30 秒预算，本地安装检查与进程清理另计。工具绑定页面提供相同主动探测入口，API 为 `POST /api/projects/PROJECT/doctor`（请求体 `{"timeout":5}`，保留本地写请求头 `X-Ergora-Request: 1`）。

`credentials_present` 仅表示 CLI/环境中存在凭据，不证明账号、额度或模型可用；`tcp_reachable` 仅证明传输可达，不证明服务协议、授权、命名空间或 Worker 就绪。`not_checked`、`not_confirmed`、超时与预算耗尽均不得视作通过。doctor 不会执行自定义命令；Claude 的认证与真实任务仍需按修复指引显式验收。`task_availability: available` 仅表示 SQLite/手动操作等本地前置条件可用，不等于正式六阶段验收。原始探测输出既不返回也不持久化，仅返回版本号或状态。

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
| `ergora project register FILE --revision REVISION` | 发布统一项目定义 | 创建时传 `--revision 0`，更新时使用当前修订号 |
| `ergora project registration PROJECT` | 检查发布状态和文件一致性 | — |
| `ergora project resume-registration PROJECT --revision REVISION` | 恢复原始发布意图 | `--revision CURRENT_REVISION` |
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
| `ergora project issue` | [记录候选操作并对账](../projects/candidate-actions.md) | `candidate-observe`、`review-link`、`review-link-show`、`writeback-prepare`、`writeback-label-prepare`、`writeback-send`、`writeback-status`、`writeback-observe` |

详见 [注册项目](../projects/registration.md) 与 [项目工单](../projects/issues.md)。

## 5. 模板、工作流与组合

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora run` | 管理自动驾驶运行与人工检查点 | `start`、`advance`、`status`、`list`、`show`、`events`、`decide`、`pause`、`stop`、`resolve`、`profile`、`distill`、`init`、`checkpoint`、`note`、`chat`、`handoff` |
| `ergora run init` | 将起始 YAML 写到标准输出或新文件 | `--workflow PRESET`、`--out FILE` |
| `ergora run start CONFIG` | 启动带检查点的工作流。加 `--no-advance` 可先冻结，暂不推进。 | `--workspace-dir`、`--leaf-skill` |
| `ergora run advance RUN_ID` | 在剩余预算内继续原运行 | `--retry-failed`、`--stream` |
| `ergora run list` | 列出运行记录 | `--project PROJECT` |
| `ergora run show RUN_ID` | 读取核验后的运行记录，输出 JSON | — |
| `ergora run status RUN_ID` | 查看当前决策、交接和近期事件 | `--events`、`--format human` |
| `ergora run pause RUN_ID` | 设置人工检查点，保留正在执行的任务 | `--format human` |
| `ergora run resolve` | 提供原 `OP_ID` 并选一种方式处理外部作业或 Agent 等待 | `--attach`、`--confirm-absent`、`--abandon`、`--complete` |
| `ergora run decide` | 最终批准时记录有证据的裁决 | `--adjudicate` JSON、`--adjudicate-file` FILE |
| `ergora run stop RUN_ID` | 请求 STOP 并核对待清理的资源 | `--reason` |
| `ergora run handoff` | 管理已验收交接的证据 | `export`、`list`、`inspect`、`attach-evidence`、`verify` |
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
| `ergora workflow plumbing graph` | `inspect`、`leaf`、`recover` | 检查已保存的图或叶节点，恢复原图。 |
| `ergora workflow plumbing candidate-check` | `authorize`, `status`, `stop`, `worker` | 授权已导出候选的固定检查、读取原始回执或停止原始作业。 |
| `ergora workflow plumbing agent` | `run`、`sessions`、`session`、`continuation-receipt`、`continue`、`stop`、`runs`、`output` | 调用已登记后端或检查原运行和会话。 |
| `ergora ops gpu-pool` | `inspect`、`request`、`cancel`、`release`、`reconcile`、`close` | 管理带子进程收割保护的显式本地 GPU 租约 |

[登记候选检查](../development/run-and-recover.md)

## 7. 审查、交接、记忆、Skill 与研究

| 命令分组 | 主要子命令 | 用途 |
|---|---|---|
| `ergora review plan` | `--base`、`--head`、`--directory` | 按固定的本地提交规划切片。可通过 `compaction-index`、`repo-health` 和 `hotspots` 查看上下文。 |
| `ergora review collect` | `--binding`、`--number`、`--requirements`、`--directory` | 采集外部 PR 或 MR 证据。 |
| `ergora review import-preflight` | [审查材料](../review/materials.md) | 导入已有的预检（`preflight`）报告。 |
| `ergora review report` | `--source-kind`、`--source-sha256`、`--manifest`、`--manifest-digest`、`--runs` | [汇总原始审查结果](../review/invoke-and-aggregate.md)，完成聚合（`aggregate`）。 |
| `ergora review inspect DIR` | `--sha256`、`--full` | 离线核验本地材料包或外部来源包。可指定最外层摘要，用 `--full` 输出完整材料。 |
| `ergora review manual` | `prepare-input`、`verify-input`、`run-input`、`prepare-graph-task`、`prepare-finding` | 将单叶评审输入绑定到已核验的来源，并准备问题验证。 |
| `ergora review prepare` | `PROJECT_DIR --from-plan DIR --slice s0001 [--plan-sha256 SHA256] --requirements FILE --directory NEW_DIR` | 核对计划和本地提交，冻结指定分片并附上跨分片索引。 |
| `ergora review bundle-slices` | `--plan DIR --slice-result FILE --output NEW_DIR` | 每个结果重复一次 `--slice-result`。查看缺失分片并交给 [`ergora-subsystem-audit`](../review/materials.md#跨分片审查) 独立复核。 |
| `ergora workflow plumbing handoff` | `verify`、`read` | 按 SHA-256 校验并读取结构化交接包 |
| `ergora workflow plumbing retrospective` | `prepare`、`check`、`export` | 以上命令用于 Skill 候选。处理其他候选时，为每个动词添加 `-memory` 或 `-workflow`。 |
| `ergora workflow plumbing retrospective observe` | `PROJECT --run ID --snapshot DIGEST --suite FILE --endpoint URL --wall-share FRACTION --cost-share FRACTION` | 在指定预算内根据已完成的运行生成一项提案。 |
| `ergora workflow plumbing retrospective verify` | `PROJECT --proposal DIGEST --suite FILE --expected-best DIGEST` | 回放两个不可变工作流并记录选择结果。[观察与回放](../improvement/retrospectives.md) |
| `ergora workflow plumbing retrospective ablate` | `--suite FILE --archive FILE --archive-sha256 DIGEST` | 离线评估已固定的配对回放归档。 |
| `ergora project memory` | `list`、`catalog`、`search`、`save`、`history`、`delete`、`restore`、`shared` | 在 SQLite 中存取与检索项目记忆 |
| `ergora project skill` | `import`、`list`、`export`、`adopt`、`activate`、`deactivate`、`rollback` | [管理项目 Skill](../improvement/skills-and-evaluation.md)。启停调整当前版本的选择状态，采用依赖已比较的评测记录。 |
| `ergora workflow plumbing evaluation` | `register`、`run`、`list`、`show`、`compare` | 运行配对评测套件并对比候选指标 |
| `ergora project research` | `run`、`query`、`list`、`show`、`cancel`、`proposal`、`review` | 采集显式 URL 的有界资料快照并评审研究提案 |

详见 [审查材料包](../review/materials.md) 与 [改进工作流](../improvement/workflow.md)。

## 8. 只读实验报告

| 命令 | 查看内容 |
|---|---|
| `ergora exp telemetry` | 按工作流和输入规模比较完成率、耗时、令牌用量、重试次数及五类被动遥测面（`surfaces`）。 |
| `ergora exp audit` | 查找集中出现的工具错误、各种运行状态下的权限拒绝、未观察到使用记录的授权和不完整的回执。 |
| `ergora exp trajectories` | 按运行 ID 查看探索路径谱系、备选方案、被拒候选、外部等待、预算扣减、审查落地结果与遥测覆盖率，并支持 `--html FILE` 静态导出。 |
| `ergora session next RUN_ID` | 针对指定运行只读投影当前围栏、阶段、允许动作、待审批门禁、原操作、剩余授权与安全 `next_command`（支持 `--json`）。 |

三条 `ergora exp` 报告命令都只读取已有状态，不启动任务，也不改变权限。先用 `--project PROJECT` 和 `--workflow ID` 筛选，再按最近更新时间选取运行记录。用 `--window N` 或其别名 `--limit N` 指定运行次数（1–1000，默认 50）。可重复传入 `--extra-home PATH`，把其他已有目录中的运行合并到同一窗口。同一项目下相同的运行 ID 只统计一次，采用最近更新的副本。默认输出 YAML，脚本可用 `--json`。为 `ergora exp trajectories` 传入 `--html FILE`（可单独使用或与 `--json` 并用）时，会将有界探索路径投影按严格无脚本内容安全策略（`default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'`）原子导出为完全转义的离线静态 HTML 面板：拒绝符号链接目标或符号链接父目录（POSIX 下通过目录描述符固定替换），在结果受字节上限截断或子列表截断时显式标注部分窗口，且始终保持 `execution_authorized=false`。

```bash
ergora session next RUN_ID --json
ergora exp telemetry --project demo --workflow ergora-dev-loop --window 30 --json
ergora exp audit --project demo --limit 10
ergora exp trajectories --project demo --window 5 --json --html ./search-path.html
```

`ergora session next RUN_ID` 完全只读，按同一快照同时核对 `fencing_epoch` 与 `latest_seq`，直接绑定既有 Autopilot 运行 ID，不创建新会话 ID、新 SQLite 表或新数据库模式版本（保持 `SCHEMA_VERSION = 3`）；它会把可直接执行的 `action_commands` 与需要人工参数的 `input_required_actions` 分离，分别核算实时运行时间/工具时钟、活跃冲刺与测量次数余额，且不在门禁摘要中透出自由文本诊断。如需在分离 Git 工作树中构建可复现 wheel 并完成本地或 SSH 核验部署（`UV_LINK_MODE=copy`、`MULTI_NLINK=0`、隔离 `python -I` 下的 `site-packages` 来源与 wheel `RECORD` 校验、`ergora doctor` 及向可写 `--home` 动态安装预设），请参阅[升级指南](../install/upgrades.md)并使用纯标准库脚本 `scripts/ci/release_deploy.py`（`--build` 需 `git` 与 Python `build`/`setuptools`/`wheel`；`--install-local` 与 `--ssh` 需 `uv`、可写状态目录及 OpenSSH SFTP 模式 `scp`/`ssh`）。

`exp telemetry` 按提供方的 `cache_included_in_input` 语义统一归算 `input_tokens` / `total_input_tokens`、`uncached_input_tokens`、`cached_input_tokens` 与 `cache_write_tokens`，并在 `wall_s` 中计入 `awaiting_acceptance` 运行已完成的执行耗时。`exp audit` 和 `exp failures` 显示命令失败特征（含 GPU OOM 与集合通信错误）、提供方最终拒绝类别和对应尝试的 `stdout.txt` 行号；`exp audit` 同时按叶子统计 `compaction_events` 上下文压缩次数，并为未终结运行输出 `active_runs` 活体快照。`compaction_events` 取决于提供方埋点：Pi 上报 `compaction_end`，Claude Code 上报 `system/compact_boundary`，而 `codex exec --json`（v0.177.3）不输出 JSON 压缩事件，因此在 Codex 上显示 `0` 表示压缩事件不可观测，而非保证零压缩。若冻结输入无法重建，`reconstruction_warnings` 会统计受影响的尝试次数。通过独立核验的遥测数据仍可用于只读观察。缺失的测量值显示为 `null`。分支未执行或回执不完整都可能导致授权缺少使用记录。如果报告显示 `truncated: true`，请缩小查询范围。

## 9. 实验反馈与核验

| 决策 | 命令 |
|---|---|
| 定位运行并比较证据 | `ergora exp list`、`show`、`failures`、`diff`、`read`、`inspect` |
| 记录归因并检查复发 | `ergora exp feedback`、`dismiss`、`triage`、`assess` |
| 查看改进提案 | `ergora exp decisions`、`history` |
| 核验并恢复证据 | `ergora exp verify`、`receipt`、`reconcile` |
| 更改本地选择 | `ergora exp adopt`、`revert` |
| 跟踪评测 | `ergora exp eval` 下的 `schedule`、`observe`、`adjudicate` 或 `summary` |

采纳时为 `ergora exp adopt` 提供 `--id`、`--expected-revision`、`--selected-digest` 和 `--verification`。检查结论后再用 `--approve` 显式确认。考虑重试前先用 `ergora exp receipt` 恢复签名回执。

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

为每次显式操作选用稳定唯一的 intent。列表与详情分页支持 `--after` 与 `--limit`，须手动沿 `next_after` 翻页。回复丢失后保留原 intent，先核查精确原会话/轮次再提交新工作。`ergora workflow plumbing agent sessions PROJECT --intent BIRTH_INTENT` 观察原出生 intent 而不调用 Agent。控制台将未决请求暂存于当前标签页会话存储并提供“检查原操作”，绝不自动重发。`stop_requested`、通知投递与已确认进程清理是独立事实。仅当领域层报告 `can_continue` 时才可续接，配置漂移或清理证据缺失会显式阻塞。常规源码与 HEAD 编辑属于正常开发行为。

当所选父轮次仍占用会话槽位时，可用 `ergora workflow plumbing agent continue` 的 `--wait-for-slot --timeout SECONDS` 选项在前台等待，等待与新轮次共享超时。命令在入口处及取得槽位后都会对账已预留的 intent。新轮次须提供当前项目修订。原会话在无关绑定更新时保持冻结上下文；若其角色绑定或项目登记发生实质变化（即使随后改回），则必须新建会话。每个准入轮次都会记录所选项目修订。等待期间保持调用进程存活，并用精确续接回执对账中断调用或检查并发预留。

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

页面与 CLI 共用持久项目状态。修订冲突后先刷新，批准前核对原 Agent 运行与证据。
