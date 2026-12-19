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
| `ergora ops state info` | 在不修改状态前提下查看数据库结构版本（`1`） | — |
| `ergora ops state backup` | 对 `$ERGORA_HOME` 执行停写后的离线可校验备份 | `--offline` |
| `ergora ops state verify-backup` | 校验离线备份目录的摘要与结构完整性 | 备份路径 |
| `ergora ops state restore` | 将已校验备份恢复到空的原始 `$ERGORA_HOME` | `--offline` |
| `ergora ops state recovery-scope` | 查看某项开发任务的完整恢复范围 | `--task`、`--expected` |
| `ergora ops services` | 查看并管理本地控制面与参考服务 | 子命令 `--help` |

运维细节请参阅 [备份与恢复](../operations/backup-recovery.md) 与 [诊断与管理服务](../operations/services.md)。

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

使用 `ergora workflow plumbing run` 或 `ergora run start` 分派图，两者共用有界执行内核。作业节点通过工作流请求选择获准的 `local` 或 `k8s` 运行器。查看 `ergora workflow plumbing graph receipts --help` 了解原始回执。Autopilot 状态提供资源测量。[回执字段](contracts.md)

| 命令分组 | 主要子命令 | 用途 |
|---|---|---|
| `ergora workflow plumbing candidate-check` | `authorize`, `status`, `stop`, `worker` | 授权已导出候选的固定检查、读取原始回执或停止原始作业。 |
| `ergora workflow plumbing agent` | `run`、`sessions`、`session`、`continuation-receipt`、`continue`、`stop`、`runs`、`output` | 按项目绑定调用后端（`--prompt FILE`），查看 Agent 运行与会话 |
| `ergora tools native forgekernel --help` | `plan`、`prepare`、`list`、`run`、`status` | 运行有界本地内核优化活动（`ForgeKernel`） |
| `ergora ops gpu-pool` | `inspect`、`request`、`cancel`、`release`、`reconcile`、`close` | 管理带子进程收割保护的显式本地 GPU 租约 |

[登记候选检查](../development/run-and-recover.md) · [图决策](../improvement/campaigns.md)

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
| `ergora project memory import-reference` | `SPECIFICATION --revision N` | 预览已有配置的导入，用 `--apply --preview-sha256 DIGEST` 应用已核对的预览 |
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
