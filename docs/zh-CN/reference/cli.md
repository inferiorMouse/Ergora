# CLI 命令参考

[English](../../reference/cli.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

可通过安装版本的解析器查看具体操作，例如 `ergora workflow run --help`。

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
   - `0`：命令执行完成（注意 `ergora run graph leaf` 等只读回查命令即使在被检查的历史运行为 `run.status: "failed"` 时仍返回 `0`）。
   - `2`：用法错误、非 TTY 下直接运行无参数的 `ergora` 或静态校验不通过。
   - 非零（`1` 或特定错误码）：运行时故障、准入拒绝、摘要不匹配或模型调用失败。

## 2. 安装校验、状态与诊断

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora doctor` | 检查 Python 版本、状态目录、已注册项目与可选扩展就绪度 | `--json` |
| `ergora ui status` | 显示当前项目摘要、运行数量与活动主题 | `--project`、`--json` |
| `ergora ui resume` | 列出指定项目的近期交互会话 | `--project`、`--json` |
| `ergora tools list` | 列出内置 Agent 与支撑组件定义 | — |
| `ergora tools profiles` | 查看安装配置档配方（`control`、`development`、`research`） | — |
| `ergora tools routing-profiles` | 列出五套内置多提供商路由预设与模型目录 | — |
| `ergora tools check` | 检查指定已注册项目的工具绑定就绪状态 | 项目 ID |
| `ergora tools remote-github` | 读取 GitHub 仓库、Issue、Pull Request 或精确分支引用 | 在所选操作中指定 `--repo` |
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
| `ergora ui terminal` | 启动内联流式终端交互界面 | `--project`、`-p`、`-c`、`-r`、`--mode`、`--model`、`--goal`、`--yes`、`--animation-mode`、`--banner`、`--allow-shell` |
| `ergora ui keymap` | 查看、覆盖或重置 `keybindings.json` 中的快捷键 | `--set`、`--reset`、`--json` |
| `ergora ui theme show` | 查看 Obsidian 色板与品牌元数据 | `--json` |
| `ergora ui theme animations` | 列出全部 26 套内置动画与本地自定义包 | `--scene`、`--json` |
| `ergora ui theme banner` | 预览单色或彩色启动横幅动画 | `--scene`、`--mode`、`--rate`、`--seed`、`--color`、`--json` |
| `ergora ui theme import-gif` | 将本地 GIF 转换为 `$ERGORA_HOME` 中的本地动画包 | `--scene`、`--id`、`--title`、`--cols`、`--max-frames`、`--fps` |
| `ergora ui pet catalog` | 列出精选的 `awesome-codex-pet` 宠物目录 | `--theme`、`--json` |
| `ergora ui pet install` | 通过精选目录标识或本地 `pet.json` 目录安装本地宠物包 | `target`、`--from-dir`、`--slug`、`--cols`、`--timeout` |
| `ergora ui pet list` | 列出本地动画包 | `--json` |
| `ergora ui pet preview` | 预览一个动画 | `--id`, `--scene`, `--color`, `--json` |

交互用法请参阅 [交互式 TUI、控制台快捷键与主题](../operations/tui-and-themes.md)。

## 4. 项目与工单

| 命令 | 用途 | 关键参数 |
|---|---|---|
| `ergora project add` | 将本地 Git 仓库注册为 Ergora 项目 | `--repo` |
| `ergora project list` | 列出项目 | — |
| `ergora project show` | 查看绑定与修订 | PROJECT |
| `ergora project bind` | 为指定项目修订号保存类型化工具或工单来源绑定 | `--binding`、`--revision` |
| `ergora project role-bindings` | 查看项目逐角色后端、模型与推理强度矩阵 | `--template` |
| `ergora project bind-roles` | 按修订号与预览摘要原子预览或应用多角色绑定 | `--profile`、`--template`、`--set`、`--tool-model`、`--tool-effort`、`--revision`、`--dry-run`、`--preview-sha256` |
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
| `ergora workflow autopilot` | 通过可复用配置档、可插拔 `auto`/`human` 节点检查点与模板监管者自动运行工作流 | `profile`、`start`、`advance`、`status`、`events`、`runs`、`decide`、`stop`、`checkpoint`、`chat`、`handoff` |
| `ergora workflow autopilot init` | 将起始 YAML 写到标准输出，或创建配置文件 | `--workflow PRESET`、`--out FILE` |
| `ergora workflow agents list` | 列出已保存的 Agent 定义 | `--role`、`--specialty` |
| `ergora workflow presets` | 列出内置工作流组合预设 | — |
| `ergora workflow lock` | 为随包预设或已安装工作流写入精确的包摘要与授权 | `--preset PRESET` 或 `ID VERSION --grant FILE`，`-o LOCKFILE` |
| `ergora workflow sync` | 核验锁文件并离线安装缺少的包 | `LOCKFILE`、`--source MANIFEST_DIR_OR_ZIP`，`--check` 仅核验 |
| `ergora workflow install-preset` | 导入预设工作流及其版本化专家 Agent | 预设 ID |
| `ergora workflow list` | 列出工作流定义 | — |
| `ergora workflow show` | 查看一个版本 | `--material` |
| `ergora workflow preview` | 在授权上限下展开图结构与权限（输出 `preview_sha256`） | `--grant`、`--admission` |
| `ergora workflow freeze-manifest` | 基于 `--preview-sha256` 冻结不可变静态清单 | `--grant`、`--preview-sha256` |
| `ergora workflow verify-manifest` | 离线校验冻结清单的内容摘要 | 清单路径 |
| `ergora workflow prepare-from-manifest` | 为单个专家叶节点装配输入包与摘要 | `--task FILE`、`--directory`、`--max-prompt-bytes`、`--original-evidence RUN_ID INPUT_SHA256 RESULT_SHA256` |
| `ergora workflow verify-input` | 离线校验已装配的叶节点输入包 | 输入目录 |
| `ergora workflow check-input` | 对项目与叶节点输入执行静态准入检查 | `--input-digest`、`--mode`、`--original-evidence RUN_ID INPUT_SHA256 RESULT_SHA256`、`--backend`、`--model`、`--effort`、`--use-project-bindings`、`--routing-profile`、`--allow-provider-switch`、`--backend-reason`、`--codex-config` |
| `ergora workflow run-input` | 在严格只读策略下调用单个已准入叶节点 | `--input-digest`、`--mode`、`--original-evidence RUN_ID INPUT_SHA256 RESULT_SHA256`、`--backend`、`--model`、`--effort`、`--use-project-bindings`、`--routing-profile`、`--allow-provider-switch`、`--backend-reason`、`--codex-config`、`--inactivity-timeout`、`--timeout` |
| `ergora run graph leaf` | 按运行 ID 离线核查原始输入、提示词与结果回执 | `--max-result-bytes` |
| `ergora workflow revise` | 检查或发布修订 | `--base-digest`, `--document`, `--check`, `--impact` |
| `ergora workflow plan-revisions` | 查看修订计划 | SELECTION |

Autopilot 的 `start`、`advance`、`status` 与 `decide` 默认输出 JSON。在 JSON 模式下可用 `--compact` 省略大段内联文本，也可用 `--format human` 查看摘要。`stop` 与各个 `handoff` 子命令也接受 `--format json` 和 `--format human`。`chat` 默认输出便于阅读的文本，使用 `--format json` 可取得结构化回复。

详见 [新手入门指南](../getting-started.md) 与 [单叶调用与回查](../definitions/workflows/leaf-calls.md)。

## 6. 图、作业与固定检查

使用 `ergora workflow run` 或 `ergora workflow autopilot start` 分派图，两者共用有界执行内核。作业节点通过工作流请求选择获准的 `local` 或 `k8s` 运行器。查看 `ergora run graph receipts --help` 了解原始回执。Autopilot 状态提供资源测量。[回执字段](contracts.md)

| 命令分组 | 主要子命令 | 用途 |
|---|---|---|
| `ergora run candidate-check` | `authorize`, `status`, `stop`, `worker` | 授权已导出候选的固定检查、读取原始回执或停止原始作业。 |
| `ergora run agent` | `run`、`sessions`、`session`、`continuation-receipt`、`continue`、`stop`、`runs`、`output` | 按项目绑定调用后端（`--prompt FILE`），查看 Agent 运行与会话 |
| `ergora tools native forgekernel --help` | `plan`、`prepare`、`list`、`run`、`status` | 运行有界本地内核优化活动（`ForgeKernel`） |
| `ergora ops gpu-pool` | `inspect`、`request`、`cancel`、`release`、`reconcile`、`close` | 管理带子进程收割保护的显式本地 GPU 租约 |

[登记候选检查](../development/run-and-recover.md) · [图决策](../improvement/campaigns.md)

## 7. 审查、交接、记忆、Skill 与研究

| 命令分组 | 主要子命令 | 用途 |
|---|---|---|
| `ergora run review` | `prepare`、`collect`、`read-source`、`prepare-input`、`verify-input`、`prepare-finding`、`verify`、`read`、`report` | 构建离线 Git/PR 审查材料包、核验问题并导出证据报告 |
| `ergora run handoff` | `verify`、`read` | 按 SHA-256 校验并读取结构化交接包 |
| `ergora run retrospective` | `prepare`、`prepare-memory`、`prepare-workflow`、`prepare-document`、`check*`、`export*`、`apply-document` | 将经核验的结论转化为来源绑定的 Skill、记忆、工作流或文档候选 |
| `ergora run retrospective observe` | `PROJECT --run ID --snapshot DIGEST --suite FILE --endpoint URL --wall-share FRACTION --cost-share FRACTION` | 在指定预算内根据已完成的运行生成一项提案。 |
| `ergora run retrospective verify` | `PROJECT --proposal DIGEST --suite FILE --expected-best DIGEST` | 回放两个不可变工作流并记录选择结果。[观察与回放](../improvement/retrospectives.md) |
| `ergora project memory` | `list`、`catalog`、`search`、`save`、`history`、`delete`、`restore`、`sync`、`shared` | 在 SQLite 或可选 ReMe HTTP 中存取与检索项目记忆 |
| `ergora project skill` | `import`、`list`、`export`、`adopt`、`rollback` | 管理版本化 Skill 并列出内置共享 Skill ID |
| `ergora run evaluation` | `register`、`run`、`list`、`show`、`compare` | 运行配对评测套件并对比候选指标 |
| `ergora project research` | `run`、`list`、`show`、`cancel`、`proposal`、`review` | 采集显式 URL 的有界资料快照并评审研究提案 |

详见 [审查材料包](../review/materials.md) 与 [改进工作流](../improvement/workflow.md)。
