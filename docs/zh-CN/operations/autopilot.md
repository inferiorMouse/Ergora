# 配置化 Autopilot 与模板监管者

[English](../../operations/autopilot.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

用 `ergora run start CONFIG` 冻结并启动工作流。加 `--no-advance` 可先检查。继续执行 `ergora run advance RUN_ID` 前，先读 `ergora run status RUN_ID`。暂停请求设置检查点，STOP 请求取消。若提交结果不确定，保留操作 ID，按[分离作业恢复流程](#分离执行与作业恢复)对账后再发送新任务。

## 1. 快速上手

运行 `ergora run init --out autopilot.yaml` 生成配置，填写项目和目标。默认的 `training-optimization-loop` 由工作区执行节点开展试验，里程碑和最终交付由独立审查节点核验。将 `WORKTREE` 设为干净的 Git 工作树绝对路径，启动时通过 `--workspace-dir` 传入，授权执行叶修改文件并运行命令。

```yaml
project: demo-opt
workflow: training-optimization-loop
goal: 在保持数值一致的前提下降低训练单步耗时
```

```bash
ergora run start autopilot.yaml --workspace-dir "$WORKTREE"
```

两个优化预设都向执行节点提供 `ergora-training-flow-map`，用于核对不确定的执行顺序与资源生命周期。

分派前检查本机预设和[后端要求](../agents/backends.md)。切换受保护的供应商时，在路由覆盖中提供 `allow_provider_switch: true` 和 `backend_reason`。

保存可复用的只读报告配置档。派发前提供任务和原始材料。Linux 原始回执要求受支持的只读工作流和人工最终验收。

```bash
ergora run init --workflow evidence-report --out report.yaml
```

在 `report.yaml` 中填写项目与目标。

```bash
ergora run profile save opt-train ./report.yaml
ergora run start --profile opt-train --leaf-skill root/author=ergora-optimization-report --no-advance
```

使用受信任的本地控制目录。新派发和预留恢复要求原 Linux 启动与单调时钟域。时钟变化后仍可查看原 Run 和发出 STOP。

如需在启动时附带一份操作者显式选定的只读外部 UTF-8 证据文件（例如配合 `--no-advance` 先冻结输入并核查准入回执，暂不推进叶节点）：

```bash
ergora run start --profile opt-train --evidence-file ./baseline.json --no-advance
```

每个本地 UTF-8 证据文件可用一次 `--evidence-file` 指定。自动驾驶拒绝含 NUL 的文本和符号链接（包括上级目录链接），冻结原始字节、字节数和 SHA-256。准入记录显示可移植文件名、字节数和摘要。只要有 Agent 叶节点将证据内联到提示词，单文件就须在 64 KiB 以内，内联上下文合计须在 256 KiB 以内。所有 Agent 叶节点都使用任务 MCP 时，每个叶节点收到最多 32 个附件的索引，每个附件至多 64 KiB。较大文件按 UTF-8 字符边界分成有序的部分。原始证据文件、材料包条目、上下文文件和源码摘录合计最多 32 项。`inputs.context_files` 使用仓库相对路径，执行后的证据可通过 `ergora run handoff attach-evidence` 回传。

脚本中使用 `ergora run profile list` 等完整命令名。CLI 也能解析唯一的命令前缀。

### 各叶节点的冻结资源

Autopilot 在准入时固定渲染策略和投影策略。每个叶节点收到共享前缀和自身指令。恢复运行需要原先冻结的依赖边、后端绑定和超时策略。交接需要已记录的审查要求与来源信息。若运行缺少这些记录，请保留原始证据并启动新运行。

图内各叶节点可以共用同一份按摘要寻址的冻结附件。叶节点输入用 URI、大小、SHA-256 和来源标识获准读取的 Skill 附件与操作者证据。任务 MCP 列出这些 URI，按字节限额读取，并通过 `next_offset` 续读。恢复运行需要保留原始清单及其附件。独立导出包自带资源，Antigravity 的 Landlock 沙箱也使用叶节点本地副本。

运行 `engineering-review` 时，可以在准入阶段给正确性审查叶节点挂载随包提供的领域 Skill。

```bash
ergora run start review.json --leaf-skill root/correctness=ergora-pretraining-reviewer
```

运行 `ergora workflow presets --skills` 或 `ergora project skill list PROJECT` 可查看所有内置共享 Skill 的 ID。

配置文件和已保存的配置档都支持 `"leaf_skills": {"root/correctness": "ergora-pretraining-reviewer"}`。键为 Agent 叶节点的完整路径，值为单个选择器或选择器列表。可重复使用该命令行选项，向配置追加 Skill。每个叶节点按选择器排序并去重后加载。

每棵完整的 Skill 目录树在运行中只冻结一份。准入记录按叶节点列出 Skill ID、目录树摘要及相对于运行目录的路径。只有被选中的叶节点能在其读取授权内收到对应指令与附件句柄。主机必须提供对附属文件的访问。任务 MCP 记录实际交付的字节范围，仅对 `exhaustive_ingestion` 合同明确指定的文件检查完整读取。在 `SKILL.md` 的 YAML frontmatter 中通过 `optional_references: [references/...]` 声明的参考文件不会内联到提示或阻塞文本模式，在任务 MCP 模式下以 `optional_reference=true` 按需暴露，并对实际读取的卡片核验原生完整投递。准入时检查完整提示的字节上限，推进和重试都会在派发前复核冻结目录树。独立导出包包含整个工作流，供操作者独立核验。后端仅接收所选叶节点的提示，任务 MCP 模式还会提供该叶获准读取的 URI。

### 将个人知识库绑定到叶节点

将私有框架或基础设施说明放在仓库外的 Skill 目录中，无需提交。目录名须与 `SKILL.md` 中的 `name` 一致，限 1–64 个小写英文字母或数字，词间可用单个连字符。前缀 `ergora-` 由内置 Skill 保留。

```bash
ergora project skill import demo-opt ../local-guide
```

首次导入会启用该名称的基线。后续候选需采纳后才会替换当前版本。默认 `activation: index` 只在任务 MCP 叶节点上列出一行说明。每个叶节点最多列出 12 项，共 4096 字节。正文及所有附件都可按需读取，未读的索引项不计入技能使用记录。文本模式跳过索引并给出提示。只有实际返回内容且通过核验的读取才计入使用记录，失败或重试前的读取也保留。清单的 10 MB 上限包括定义、编译材料和每棵不同的技能目录树。自动选择超限时，系统跳过超出部分并报告 `project_skill_budget_capped`。

在文件头设置 `applies_to: {workflows: [engineering-review], roles: [reviewer], leaves: [root/correctness]}` 可限定范围。同一维度内匹配任一项，不同维度须同时匹配。纯审查工作流只自动选择显式限定范围的技能。盲提案叶始终排除。使用 `activation: eager` 可在预算内直接附加，必须指定范围。使用 `activation: manual` 可仅保留显式绑定。

用 `ergora project skill deactivate demo-opt local-guide` 暂停自动选择，使用 `activate` 恢复。两条命令均可传入当前版本头的 `--expected-revision`，修订号过期时拒绝变更。单次运行可用 `--no-project-skills` 禁用或用 `--project-skills` 启用自动选择，配置档可写 `project_skills: false`。显式绑定仍然生效。

将导入结果中的完整 `digest`（64 位小写十六进制）赋给 `DIGEST`，在同一项目的 `engineering-review` 运行中使用。

```bash
ergora run start review.json --leaf-skill "root/correctness=project:local-guide@${DIGEST}"
```

也可以在配置文件或配置档中将 `<sha256>` 替换为该摘要。

```yaml
leaf_skills:
  root/correctness: ["project:local-guide@<sha256>"]
```

同一运行中每个名称只能绑定一个版本，盲提案叶禁止追加 Skill。准入记录会保存选择器与来源。恢复时只读取冻结清单，切换当前版本或删除本地副本都不会影响已准入的运行。所选后端能读取这些内容，请妥善保护运行目录和导出包。

### 运行作业基准测试

使用仅含三个叶节点的已安装工作流。将作业请求绑定到根输入。只读实验规划者 `experiment-planner` 依赖该作业，独立的必需只读审查者 `reviewer` 依赖前两者。固定两个 Agent 的引用并使用已授权的作业能力。叶节点和输入均可自行命名。

将 `loop.feedback_node` 设为审查者的完整路径。例如，若工作流包含 `root/sample`、`root/select` 和 `root/assess`，可将作业请求绑定到 `driver` 输入，并选择 `root/assess` 作为反馈节点。指定指标、比较方向和目标。在 `loop.benchmark` 中冻结作业请求、初始候选、允许的候选摘要、基线、工作负载、质量判据、约束和单位。本地请求固定驱动文件的 SHA-256。严格本地评分还要求通过 `executable_sha256` 固定可执行文件。Kubernetes 请求固定镜像摘要且重试次数为零。启动时传入匹配的 `--allow-tool job.local` 或 `--allow-tool job.k8s`。

每个测量轮次结束时，检查点读取成功作业的原始输出，按配对样本的候选列重算均值。只有独立评审、质量判据、评分窗口和相对初始基线的漂移检查均通过，且指标严格改善，才更新当前最优候选。基线漂移容差默认为零。严格黑盒评分还要求挑战者提交官方证据，对冻结的比较对象交错测量 8 至 128 对有效样本，且不启用性能剖析。配对自助法 95% 区间的下界必须严格高于冻结的改进阈值。授权要求等价性检查时，还须提供独立的等价性证据。

连续两轮改善不足 1% 且距目标超过 10%，或连续两轮因同一资源限制发生内存不足，会触发停滞判定。若已显式授权诊断，可在剩余预算内使用下一个普通轮次运行微基准，超时为 180–300 秒。诊断证明的物理界限必须适用于冻结约束下的所有候选。当设计与独立评审均佐证该界限时，状态与已验收的交接包将 `loop_stop_reason` 记为 `ceiling_reached`，并在 `decision_card` 中记录当前最优候选、物理瓶颈及可能放宽的约束。

## 冻结文件与仓库检查

若只读叶节点需要查看来自 `--workspace-dir` 的基线或候选，请使用已注册的检出目录或其关联工作树。独立克隆即使指向同一提交，也无法通过该准入检查。显式指定 `inputs.repo_view` 时，初始视图来自已注册的仓库，下游评审仍需查看工作区候选。

自定义工作流在根 `workflow.json` 声明 `"trial_roles":{"writer":"root/execute","reviewer":"root/review"}` 来启用试验台账。唯一写入者需要工作区写权限和命令执行权限，可选用任务 MCP 的 `web_search`。独立只读审查者必须依赖写入者且审查为必需。可另行指定上游 `planner`，它须能只读访问工作区和实验台账。执行仍需显式授权工作区。

`training-optimization-fork` 由 `root/calibrate` 使用试验预算并请求测量，`root/review` 独立审查已采集的候选。纯文本节点 `root/propose` 只接收问题简报，无法访问工作区、实验历史或共享案例。盲节点不能承担试验角色。在最终验收时执行 `decide RUN_ID revise` 会保留提案，从校准节点重新开始。

在 `training-optimization-loop` 中，显式指定的初始视图必须与工作区基线一致。执行节点从台账读取试验记录和当前保留提交。若收益已核验但尚未达标，审查者可保留收益并请求继续迭代。已拒绝的提交保存在 `refs/ergora/abandoned/<run_id>/r<n>`。若工作树不干净、分支或提交意外变化，运行会暂停以便核对。结束运行前请检查 `working_incumbent_head`。

评估结果前请先查看 `workspace/ws-*.md` 的开头。章节索引给出从 1 开始的行号范围，便于按需读取。若差异或日志被截断、读取失败或采集达到上限，这里会给出提示。达到上限后，额外遗漏的文件数量未知。

密封工作区回执在 `diff_paths` 中记录重命名前后的路径，在 `evidence_paths` 中记录采集文件的完整名称。即使补丁被截断，或文件仅在证据目录中提供，范围检查仍使用这些路径。补丁或日志中的文本无法声明额外路径。

自动驾驶先为任务文本、任务文件、源码摘录和需要写入提示词的证据预留内联空间，再按声明顺序处理 `inputs.context_files`。文件原始大小不超过 65,536 字节且内联总量不超过 262,144 字节时，完整文件保留在提示中。每个上下文文件必须是有效的 UTF-8，不含 NUL 字符，且不超过 8 MiB。超过单文件或累计内联额度的文件完整存入本次运行的制品目录。继承的读取授权覆盖该工作区路径的叶节点收到虚拟 URI 和摘要，原文件删除后仍能分页读取或查询原始字节。未显式指定的模式可解析为 `task-mcp`。若显式模式或后端不兼容，准入会指出受影响的叶节点。

检查已提交的源码时，将 `inputs.repo_view.commit` 设为完整 Git 提交 OID，可在 `inputs.repo_view.paths` 中列出相对路径。任务 MCP 叶节点须继承 `workspace` 读取授权。准入记录含提交和实际模式。宿主一次性固化普通 Git 文件，叶节点可列举、读取和搜索冻结树。工作树中未提交的改动不在视图中。已准入的 `review.hotspots` 节点可以直接使用核验后的 `--review-packet DIR`。命令作业仍须提供选定的请求、shell 权限和 `--allow-tool`。

只读任务与私有暂存区内的探索沿用原有轮次和时间授权。命令工具声明写入、网络访问或共享导出时，运行会在派发前展示所选动作。批准时须提供显示的 `--decision-id`。运行时间耗尽后只能中止。循环轮次用尽时，运行暂停等待最终决策。基准记录会标明反复停滞的情况，循环可在剩余预算内继续。继续执行需要新授权。显式人工关卡、独立评审和基于所有者回执的人工终审仍然适用。

## 分离执行与作业恢复

在 Autopilot 工具节点选定的作业请求中设置 `detached` 为 `true`，授予相应的 `--allow-tool job.local` 或 `--allow-tool job.k8s`，并审批需要确认的外部动作。省略该选项时，调用方会等待作业结束。宿主用冻结的请求执行 `job_submit`。提交后驱动返回，运行状态为 `waiting_external`（WAITING_EXTERNAL）。模型和派发工作进程可以退出。本地 GPU 作业由独立进程负责守护和清理。

用 `ergora run advance RUN_ID` 查询原作业。执行期间运行保持等待。成功后，后继节点会收到已核验的原始输出。失败、取消或超时按原预算结算。用 `ergora run stop RUN_ID` 请求取消，并查看返回状态确认清理结果。

如提交回执丢失，Autopilot 最多按操作键查找三次。提供方不支持查找或无法确定结果时，操作进入 `unknown_resolution_required`，运行进入 `needs_reconciliation`。从停止原因中获取操作 ID，在原提供方核实情况后选择一条命令。

```bash
ergora run resolve OP_ID --attach HANDLE --note "已核实原作业 UID"
ergora run resolve OP_ID --confirm-absent --note "已核实未创建作业" --json
ergora run resolve OP_ID --abandon --note "结束运行"
ergora run resolve OP_ID --complete --note "外部训练作业已完成"
```

- 关联原作业时，可提供 UID 或带引号的完整 JSON `JobHandle`，尝试身份与提供方范围须与原请求一致。Kubernetes 使用非默认控制器标签时，请提供完整句柄。
- 只有确认未创建作业后才能声明缺失。再次推进时，重试会使用新键，仍受审批和剩余预算约束。
- 放弃操作会结束运行。再次推进时，Autopilot 请求取消已关联的提供方作业并等待清理确认。若缺少句柄，或属于执行器上报的 `external_wait` 外部等待，外部清理仍由操作者自行负责，请在提供方手动核实。
- `--complete` 仅适用于工作区执行器的 `external_wait` 交接（`waiting_external`）。当执行器因排队中的外部作业主动挂起时，Autopilot 锁定暂停时的工作区提交、继承暂停前落盘的证据文件，并在等待期间不计入执行耗时。外部作业结束后，先运行 `ergora run resolve OP_ID --complete [--note ...]`，再运行 `ergora run advance RUN_ID` 携带已绑定的外部操作诊断信息并在核验暂停提交后恢复执行器。 已用的执行时间和测量次数不会恢复。续接说明与操作员的决议保存在 `continuation/resume.json`，超长说明可按内容摘要核对。

`external_wait.summary` 须为非空单行文本，最多 2000 个字符。多行续接说明写入 `resume_hint`。

每次决策都记录为 `external_operation_resolved` 事件。再次运行 `advance` 将结果应用到图中。前缀 `r` 同时匹配 `run` 和 `resolve`，运行类命令请用 `run` 或 `ru`。

## 优化试验

内置执行节点默认使用 `high`。要仅为执行节点开启持续推理，可在运行配置中单独指定其路由。

```yaml
routing:
  node_overrides:
    root/execute:
      backend: codex
      model: gpt-6.3-astra
      effort: persistent
```

审查节点保留自己的推理强度。`admission.routes` 分别记录各节点请求和实际使用的强度。选择 `persistent` 后，除非显式设置 `inactivity_timeout_seconds`，节点可持续静默直到已预留的截止时间。STOP 与原始硬时限仍生效。主机会从剩余运行时间中为下游审查、宿主核验、工作区采集和清理预留时间。

非试验流程中，设剩余运行时间为 `R`，写入叶节点可用的硬时限为 `H`，单位均为秒。采集与清理预留 `min(120, 0.10 × H)`。开发或排障的必需审查预留 `min(480, 0.35 × R)`，Template Forge 的宿主核验预留 `min(600, 0.40 × R)`。两者均无待办时，下游预留为零。写入节点可用时间为 `max(0, min(H - capture, R - downstream - capture))`，其中包含内联验收命令的时间。

在 `inputs.problem_brief` 或 `inputs.extra.problem_brief` 中任选一处提供简报。主机冻结目标、硬约束列表、测量目标、相关物理原理摘要以及可选的 `profile_summary`、`roofline_gap`、`runtime_stack`、`falsified_leads`，将同一份事实交给提案、写入和事实审查节点。直接传入 `inputs.problem_brief` 会在准入时拒绝未知或禁用键；嵌套传入 `inputs.extra.problem_brief` 则只投影上述允许字段并结构化剥离嵌套禁用键（所供文本本身的客观中立性仍由操作方负责）。新增的四个扩展字段仅在显式简报准入后生效，不会从未准入的扁平 `inputs.extra` 回退路径透出。显式提供简报时，`blind_problem_brief` 盲提案节点仍严格离线、无工具（`text-only`）且无工作区权限。若工作流显式将离线只读叶子配置为 `inputs.extra.leaf_projections.<leaf>: fact_rich_narrative_blind`，主机除冻结的 `problem_brief` 外，仅通过 Task MCP 提供不含 `.git` 与 `.ergora/` 的只读固定仓库快照（`write=[]`、`shell=False`、`network=[]`），同时剥离上游作者叙事、操作方证据、上下文文件、源码摘录与历史试验台账；预设锁定的 `blind_problem_brief` 叶子不能放宽为 `fact_rich_narrative_blind`。开发范围限额单独使用 `inputs.extra.hard_constraints.slice`。

### 推进当前最佳版本所需的证据

试验工作流通过顶层 `measurement_contract` 授权测量。指定正整数 `shot_limit`，在 `configurations` 下按名称提供非空 JSON 对象，并固定 `workload_digest`、`hardware_class`、`scoring_window_digest`、`comparison_policy_digest`、`metric`、`unit` 和 `direction`（`at_most` 或 `at_least`）。摘要使用小写 SHA-256。主机冻结配置内容与验证脚本。试验工作流不使用 `loop.feedback_node`。

将 `acceptance_command.argv` 设为运行 Ergora 的 Python 绝对路径、`-I`、`-B` 和检出目录外无符号链接的 `.py` 脚本绝对路径。离线脚本读取 `ERGORA_MEASUREMENT_CONTRACT` 指向的冻结输入。默认的 `pinned_local_verifier` 在标准输出返回完整的测量 JSON。远端 `provider` 需要宿主注入同名 `MeasurementProvider`，由它按原作业 UID 采集。脚本另读 `ERGORA_MEASUREMENT_RECEIPT`，核验后输出 `{"measurement_ref":"<SHA-256>"}`。仅指定提供方名称不会创建远端作业。

通过 `--measurement-provider "$PROVIDER_DIR/collector.py:build"` 加载可信的宿主 Python 代码。文件须为候选工作区外的绝对路径，不能有符号链接、符号链接祖先或硬链接。符号可以是实例或无参工厂。若指定 `--measurement-provider-config`，工厂接收一个 JSON 对象，可传入工作区外的普通文件或内联 JSON。不要把密钥放进命令行。实例的字符串 `provider` 必须匹配合同，且须实现 `submit`、`lookup`、`cancel` 和 `collect`。

在 `start` 时指定提供方，并在后续的 `advance`（含 `--retry-failed`）、`decide`（含 `extend`）和 `stop` 命令中再次提供相同参数。运行记录不会保存加载参数。预览不加载宿主代码。

`collect` 可以在 `receipt` 同级返回 `host_summary_markdown`。该字段可省略或设为 null，提供文本时须为非空白 UTF-8 字符串，最多 16 KiB，且不含 NUL 字符。宿主在读回时封存原始字节。审查者和后续写入者可通过 Task MCP 列出 `experiments/r1/m1/` 并读取 `host_summary.md`。若遇重名，文件名会加下划线前缀。摘要标记为 `authority_effect=none`，不能认证指标或解除阻塞项。

对于可比的测量，台账记录配对样本中候选和基准的均值 `score` 与 `comparator_score`。`delta_score` 等于候选均值减去基准均值。当方向为 `at_most` 时，负值表示改善。

检查回执中的 `requested_isolation` 和 `effective_isolation`。`pinned_offline_verifier` 仅读取已暂存的测量输入，无法访问候选工作树。[`read_only_detached` 打包脚本](#模板工坊与宿主检查)可以检查独立快照。两种配置在 Linux 上都禁止套接字、写入和截断，包括使用 `landlock_v1_seccomp` 时。普通验收要求 Landlock ABI 4 或更高版本和 seccomp。

执行节点在 `artifacts.response` 字符串内交回 `{"measure_request":{"candidate_commit":"<完整提交 ID>","configuration_ref":"<配置名>","purpose":"trial"}}`。主机核验干净的提交，在 `refs/ergora/trials/<run_id>/r<round>/m<ordinal>` 固定它，并在发送前原子记录扣减、待处理测量与操作意图。效果不明时，按原操作核对，不能重发。`external_wait` 只记录已知句柄，无法证明测量结果。

`trial` 结算后，执行节点以新尝试继续，比较基准不变。若探索结束时干净地回到原版本，无待核对操作或保留的质疑，且尚未到最终交付，可以记录原因并跳过本轮审查，不产生批准。`milestone`、质疑获准后的复核和最终交付都需要新的盲审。相同条件下两次可比测量未取得收益会触发一次 `stagnation_advisory`。内存不足、数值拒绝和基础设施故障单独统计。

候选已测量时，将审查事实清单（Reviewer Factual Manifest）中的 `measurement.receipt_sha256` 填入 `measurement_ref`。该摘要标识主机为本轮候选和比较基准核验的回执。写入者的声明和核验脚本的标准输出摘要均不能用作此引用。

审查者在 `artifacts.response` 中提供 `candidate_disposition`、`measurement_ref`、`measured_delta_summary` 和 `falsified_constraints`。主机从已认证回执核对候选、比较基准、工作负载、质量、未插桩配对样本及清理结果，独立计算收益。已核验的收益可用 `advance_incumbent` 保留，未达标时可同时请求 `request-changes`。明确失败的候选可用 `discard_to_incumbent` 回退。提交未变时用 `diagnostic_only`，最终验收需要人工决定。没有测量且不推进时，引用可为空。未核验观察、超时、回执缺失或基础设施故障会保留候选以供核对，不能自动批准。

可在 `amendable_rules` 中按规则 ID 预先声明 `kind`（`comparison_noise` 或 `parity_tolerance`）、`tolerance` 和 `replacement`。执行或审查节点可附上 `assumption_challenge` 和 `salvageable_candidate`。只有与同一候选、规则和合同绑定的已认证反例才能触发 `pending_decision.decision_card`，每轮最多一次。核对后执行 `ergora run decide RUN_ID amend_contract --decision-id ID`，或用 `reject_challenge` 保留原裁决。修订保留原始证据并生成新版本，随后重新评分，必要时用剩余次数重测。时间、次数及安全条件保持原约束。

## 模板工坊与宿主检查

安装 `template-forge`，向自动驾驶提供干净的 Git 工作区。离线作者 `root/author-and-pack` 可以证明原样复用、精简现有包或交付固定依赖闭包的产品。把设计理由放在证据目录的 `notes/` 下。独立离线审计者 `root/adversarial-stress-auditor` 首先只看到宿主观测和匿名提交清单，可按需申请查看指定原件。作者测试仅作探索。作者评论和审查批准都不能认证产品。

1. 启动时配置可信的 `acceptance_command`，使用 `isolation: detached-worktree`，在作者的干净提交上核验实际包、依赖、锁定信息和有效权限。成功后向标准输出写入未截断的 JSON 对象，包含 `product_inventory`（已安装产品的固定版本与摘要映射）或其规范摘要 `product_inventory_sha256`。

    仅检查数据时，可在 `acceptance_command` 内设置 `read_only_detached: true`。`argv` 依次使用宿主的 `sys.executable` 原路径、`-I`、`-B` 和工作区外 Python 脚本的绝对路径。准入时固定脚本摘要。所有路径均不可写，请预先备齐本地依赖库。Landlock ABI 1–3 依靠只读 seccomp 禁止联网，ABI 4 及以上同时启用 Landlock TCP 限制。普通验收仍要求 ABI 4 及以上。打包验收不能授权试验测量。

2. 通过自动驾驶 `StartOptions` 或推进、决策、重试接口提供可信的 Python `counterfactual_provider(scope)`。宿主传入 `run_id`、`round`、写入叶 `leaf`、`attempt`、`head`、`workspace_sha256` 和 `product_inventory_sha256`。依据这些身份及独立暂存的各实验组、冻结用例、授权、运行配置、评分器和预算构造 [`ComparisonManifest`](../../../src/ergora/improvement/template_forge_eval.py)。返回 `HostComparison(manifest, stages, key, runner=runner)`，也可用 `archive=original_bytes` 提供对应执行的认证归档。密钥、隐藏对照和评分器始终留在 Agent 授权范围之外。[宿主测试夹具](../../../tests/fixtures/autopilot_support.py)用合成负载演示该接口。
3. 调度器在预订审计票据和冻结审计输入之前核验独立工作树的证据与当前干净 HEAD，执行比较前先持久化请求并预留运行时间。命令行运行缺少宿主提供方和匹配的已封存检查时，会停在 `host_check_required`。通过宿主接口补充检查。比较失败后需要修订或中止，普通人工批准不能替代 `template-forge.counterfactual`。

结算前请保留原评分器日志。恢复时仅扣除一次未结算的预留时间，并重新核验已封存的原归档。若无法确认评分器进程树已清理，即使收到 STOP，运行也会保持在 `needs_reconciliation`。恢复需要原始清理回执和比较证据。调度器不会重复派发已记录的比较请求。

审计者核对包、复用证据、对照以及 `certifies_candidate=true` 的匹配 `host_verified` 回执。结算、冷读和交接均根据原始归档、比较清单、裁决、获胜实验组、产品清单及摘要，核对派发时和当前最新的回执。即使清单一致也不能更换归档，同一范围后续失败或同一 HEAD 的前次尝试都无法认证当前尝试。RSI 发布与重试必须绑定同一获胜产品。是否采纳仍由人另行决定。

组合中的检查按冻结图解析唯一上游写入者。修订重跑受影响的写入者和必需审查。模板工坊回到 `root/author-and-pack` 并复用同一份设计档案，不重新调研。

## 可选设计评议

新建工作流、调整拓扑或重新设计权限、隔离、验证方式时，可以先用 `ergora-design-council` 收集独立提案。没有档案时，预览和 `run_started` 可在作者调用前给出建议，无需确认。将工坊和独立验收配置保存为 `forge.yaml`，按需选择以下启动方式。

```bash
ergora run start forge.yaml --preview
ergora run start forge.yaml --with-design-council
ergora run start forge.yaml --evidence-file ./design-dossier.json --no-advance
```

预览不调用 Agent，也不调研。组合启动先执行评议，再冻结工坊。若单独执行，配置 `workflow: ergora-design-council`，保留 `design_dossier.path` 指向的文件，并通过 `--evidence-file` 导入。即使改名，导入也会验证档案摘要、来源项目、回执和原始证据。带有写入者的运行和评议运行都拒绝通过任务、上下文、结转阻塞项或操作员反馈传入完整档案和不可信调研文档。缺少所需模型家族或评议失败时，组合停止。

两名只读检查者使用不同模型家族。宿主在技能选择、过滤、溢出与提示词适配后，按实际简报、仓库提交、授权清单、权限和中性卡片摘要核对 `common_premise_digest`。检查者看不到对方的回答，默认不接收历史经验。`--council-neutral-lessons` 仅允许相同的事实卡片。自建基础设施前，先比较删除、复用仓库助手、已装工具与成熟软件包的可行性，记录官方来源与版本、适用性、维护成本、许可和离线可用性。

有实质争议时，用 `--council-disputes disputes.json` 发起第二轮聚焦交流。可用 `--council-round-one FILE` 复用首轮档案。争议类别为 `authority`、`correctness`、`capability` 或 `cost`，引用已提交文件、调研快照引用或提案输出摘要。保留原始提案和未解决的异议。

```json
[{"category":"authority","claim":"核对哪一步需要写权限","references":["README.md#L1"]}]
```

`--council-url` 和 `--council-query` 可请求宿主调研公开资料。即使默认允许私有访问，仍执行出站过滤。有限摘录保留网址、快照引用和截断标记。外部资料保持 `untrusted_external_evidence` 和 `execution_authorized=false`。档案无权选择命令、评分器、权限、预算、目标地址、凭据、密钥、信任根或采纳对象。

| 资料与写入者的有效隔离 | 交接行为 |
|---|---|
| 未使用网络资料 | 按原授权继续。 |
| 使用网络资料且文件系统、凭据、出站访问均强制隔离 | 向写入者挂载封存档案。 |
| 使用网络资料且隔离仅为建议，包括 `current-container` | 在写入前的 `node_checkpoint` 检查档案与策略，决策同时绑定二者。 |
| 上述建议性隔离且显式传入 `--trust-advisory-writer-egress` | 记录剩余风险后继续。Shell 出站策略仍为建议性。 |


## 2. 默认全自动、受控并发、超时语义与可插拔检查点

默认行为如下：

- 所有只读 DAG 叶节点默认自动流转（`default_gate: auto`），底层通过冻结清单（`prepare-manifest`）与逐叶冻结输入包（`prepare-from-manifest`）执行，并通过 `agent_runs.inspect_run` 校验原结构化结果与 SHA-256 回执后，将上游正文证据传递给后继叶节点。
- 彼此无依赖且已就绪的 DAG 分支可在 `budget.max_concurrency` 上限内并行推进（同时受冻结图依赖边与祖先并发配额约束）。
- 准入记录和启动事件同时列出配置上限 `configured_max_concurrency` 与生效上限 `effective_max_concurrency`。终端界面显示生效上限。依赖关系仍可能进一步限制并行度。
- `budget.min_leaf_start_seconds` 取值为 0 至 3,600 秒，默认 0。启动门槛只取决于操作者的显式设置。剩余时间不足时，叶节点保持待执行状态，运行在预留尝试前暂停。若允许延期，可选 `extend --wall-seconds N`，也可以中止。延期不会重置已预留尝试的截止时间。重新启动的写入节点最多获得获批的增量，仍受原单叶时限约束。已消耗的活跃时间和测量次数继续计入预算。
- 省略模式时，若主机、SDK 与所选后端均支持 `task-mcp`，只读叶会优先使用该模式。否则准入报告会说明回退到 `text-only` 的原因。两种模式都不可用、显式模式不兼容或无法交付必需的冻结资料时，准入失败。严格 `blind_problem_brief` 盲提案固定使用 `text-only`，而显式启用的 `fact_rich_narrative_blind` 叶节点要求只读 `task-mcp`、经认证的 `problem_brief` 以及不含 `.git` 与 `.ergora/` 的固定仓库快照（且不会放宽同级节点的模式或仓库授权）。获授权的工作区写入叶使用 `workspace-task-mcp`。在 `task-mcp` 模式下，超出提示词容量的上游叶输出会自动溢出到只读外部制品中，下游综合与审查叶可通过 `ergora_task` 分页读取或检索，避免触发 `PromptCapacityError`。
- 叶节点输出会重置空闲计时器。空闲超时默认为 1,200 秒。Codex `persistent` 的默认空闲时限随实际硬截止时间确定，操作者可以显式指定更短的时限。工程审查叶节点的默认硬时限为 3,600 秒。按已安装工作流标识启动或将其嵌为子模板时同样生效。
- 可在 `routing.node_overrides` 中分别设置 `leaf_timeout_seconds` 与 `inactivity_timeout_seconds`。每个字段依次取叶节点、最近的祖先覆盖项、显式运行预算、所属工作流默认值及全局默认值。祖先条目只接受超时字段。例如，`root/review` 可设定子树的空闲时限，`root/review/correctness` 可另设硬时限。显式设置 10 至 86,400 秒的 `budget.wall_seconds` 后，显式叶节点与空闲时限可延长到该授权值。超过 3,600 秒的原生自动驾驶派发需要 Linux 同次启动时钟，将已预留的截止时间绑定到原尝试、轮次、叶节点和已准备的输入。省略运行时间授权时，显式字段的上限仍为 3,600 秒。节点的两个时限均来自显式设置时，空闲时限不得超过硬时限。
- 查看 `admission.resolved_timeouts` 可得知每个叶节点的时限与来源。派发时还受整图剩余运行时间及作业原始授权时限的约束。恢复仍在执行的尝试时沿用原始截止时间。作业工具在提交时执行自身时限与剩余运行配额。它们没有流式输出活动接口，准入阶段会拒绝对这类工具指定节点级空闲时限。
- 审查叶节点默认采用 `review_requirement: required`（必需）。只有必需审查者给出 `request-changes` 才会触发自动修订。若尚未达到 `budget.max_rounds`，Autopilot 将审查意见带入下一轮。
- 将 `loop.revise_from` 设为叶节点完整路径，可在审查后重跑该叶节点及其下游。指标循环必须重新执行反馈节点。已绑定试验角色的工作流必须对照当前基线重新执行写入和审查节点。若保留的必需审查节点要求修改，最终检查点会等待操作者决策。基准测试每轮重新测量。
- 在根工作流或 `loop` 中声明 `revise_routes`，可按结果选择重跑起点。例如，配置 `{"source":"root/check","default":"root/plan","routes":{"local":"root/edit"}}` 后，若检查节点的原始结果给出 `artifacts.revise_route = "local"`，则重跑编辑节点及其下游。JSON 空值选择默认起点，未知路由会导致运行失败。每个起点都必须覆盖信号源和反馈生产者，保留盲节点，并覆盖已绑定试验的写入和审查节点。
- 自定义工作流可通过 `stop_on` 声明只读生产者和允许的处置。主机核对 `stop_disposition` 和 `evidence_refs` 后可在写入前停止，不产生批准或交接。`troubleshoot-loop` 由 `root/develop` 诊断并处理问题，`root/review` 负责独立审查。
- 启用 `auto_accept: true` 时，必须至少有一位 `required` 审查者，且每位必需审查者都须明确给出 `approve`。`advisory`（建议性）结论供操作者参考，不触发自动修订，也不阻止自动验收。格式无效的建议性结论标为 `unknown` 并注明契约缺口。交接时仍须核验每位已执行审查者的回执。
- 所有叶节点完成后默认停在最终验收门禁 `final_accept`（`status: awaiting_acceptance`），生成结构化 `acceptance_report` 供操作者最终确认。

### 宿主冻结的验收清单

对于多需求里程碑（如 `dev-loop` 或 `troubleshoot-loop`），可选配置 `inputs.acceptance_checklist`，传入最多 64 项的非空列表。每项可以是纯字符串（自动规范化为 `item-1`、`item-2` 等），也可以是包含 `id`、`requirement` 及可选 `verification` 的映射：

```yaml
inputs:
  acceptance_checklist:
    - id: req-api
      requirement: 准入阶段按 fail-closed 拒绝非法载荷格式
      verification: pytest tests/test_acceptance_checklist.py
    - 省略 inputs.acceptance_checklist 时保持零额外开销
```

准入阶段按 fail-closed 校验清单（拒绝空列表、重复 ID、空白需求、未知字段或超限载荷），并将 `initial_context.acceptance_checklist` 与 `admission.acceptance_checklist_sha256` 一并冻结，在冷恢复和回执核验时复核摘要一致性。宿主向非盲写入叶与审查叶只读投影 `Acceptance Checklist (Host-Frozen, Read-Only):`，同时严格排除 `blind_problem_brief` 与 `fact_rich_narrative_blind` 盲节点。启用清单后，必需审查者只有在 `artifacts.response` 中返回包含 `checklist_results: [{"id": "...", "status": "passed"|"failed"|"unverified", "evidence": "..."}]` 的 JSON 对象，且覆盖全部已准入条目 ID、每项均为 `status: "passed"` 并附带非空 `evidence`（不得缺失、重复、夹带未知 ID 或存在 `failed`/`unverified` 项）时，才能获得已接受的 `approve` 结论；否则宿主按 fail-closed 阻止批准并记录 `review_contract_gap`（`kind: "acceptance_checklist_incomplete"`）。省略 `inputs.acceptance_checklist` 时零开销，既有审查行为完全不变。

如需在编译后的 Agent 叶节点（执行前 `before`、执行后 `after` 或前后 `both`）暂停等待人工决策，可在配置文件中使用 `human_gates` / `checkpoints`，或在启动时传入 `--human-gate`：

```yaml
project: demo-opt
workflow: training-optimization-loop
goal: 分析瓶颈并评估优化候选方案
budget:
  wall_seconds: 1800
  inactivity_timeout_seconds: 600
  leaf_timeout_seconds: 900
  max_concurrency: 2
  max_rounds: 3
  checkpoint_ttl_seconds: 3600
human_gates:
  - execute
  - final_accept
checkpoints:
  review:
    mode: human
    when: after
inputs:
  context_files:
    - docs/perf-notes.md
```

启动时与运行中均可指定 Agent 叶节点的完整路径（`root/execute`）、唯一后缀（`execute`）或 `final_accept`。最终检查点在本轮结束后生效。`root/gather` 等结构性汇合节点不能作为检查点目标。

示例沿用各叶定义中的后端、模型和推理强度。在登记的工作区创建 `docs/perf-notes.md`，或将其替换为仓库内已有文件的相对路径。

受限 Codex 叶节点会忽略用户配置。如果用户配置选择了自定义推理服务，自动驾驶会在派发任何叶节点前停止，即使已设置 `OPENAI_API_KEY`。请为 `run start` 指定 `--codex-config ./inference.toml`，或在保存的配置档或配置文件中设置 `routing.codex_config`。命令行参数仅在本次运行中覆盖 `routing.codex_config`。如果已设置 `routing.backend_configs.codex`，两者的路径必须一致。如需显式选择内置服务，可传入仅含 `model_provider = "openai"` 的文件。只有推理配置生效，工具权限仍由工作流决定。[Codex 推理设置](../definitions/workflows/leaf-calls.md#调用准备好的叶)

## 3. 查看状态、实时流式进度、决策、调整检查点与停止

状态中的 `fencing_epoch` 每次提交运行记录时递增。读取进度时，首次请求返回末尾一页。之后传入上一页的 `last_seq` 读取后续事件。运行目录保存冻结的清单、输入、轮次归档与工作区证据。恢复时请使用[完整备份](../architecture/state-migrations.md)。

每次在人工检查点暂停时，Autopilot 都会生成携带唯一 `decision_id`和可选过期时间（`checkpoint_ttl_seconds`）的待决策卡片。聊天审批绑定到所显示的标识。由所有者回执支持的决策和外部动作决策要求提供该标识。普通命令行决策可省略标识；提供时会拒绝发给其他卡片的决策。叶派发、周期耗时心跳、并行分支状态、检查点暂停与终态回执等结构化事件均会按运行内序号写入 SQLite，并通过 `events` 接口、CLI 实时流式输出与 TUI 实时面板展示：

用 `ergora run list --project PROJECT` 查找运行 ID，用 `ergora run show RUN_ID` 单独查看已核验的运行记录。`ergora run pause RUN_ID` 为首个未完成的叶节点设置人工检查点。未派发时在执行前暂停，已经批准或正在执行时在执行后暂停。所有叶节点均已完成时，在最终验收处暂停。已有的决策卡片会原样保留。调度器到达检查点时才会暂停，该设置会保留到后续轮次。对空闲运行使用 `advance` 推进，用 `status` 查看待决策卡片，再用 `decide` 继续。用 `checkpoint` 修改指定节点的策略。

```bash
# 只读投影当前围栏、待审批门禁、剩余授权与安全下一步命令
ergora session next RUN_ID --json

# 查看运行状态、待决策卡片与各叶节点原回执（可附带最近事件）
ergora run status RUN_ID --events

# 读取结构化进度事件（派发、心跳、完成；支持 --after 与 --ndjson）
ergora run events RUN_ID --after 0

# 在启动或推进期间向 stderr 实时流式输出进度，同时保持 stdout 为纯净 JSON
ergora run start --profile opt-train \
  --inactivity-timeout 600 --max-concurrency 2 --stream --stream-format human

# 对当前暂停检查点执行通过、退回修订或中止
ergora run decide RUN_ID approve --decision-id DECISION_ID --note "同意推进"
ergora run decide RUN_ID revise --decision-id DECISION_ID --note "补充 batch=8 方差数据"
ergora run decide RUN_ID abort --note "切换工作负载"

# 在运行中按原运行身份动态插入或移除叶节点检查点
ergora run checkpoint RUN_ID execute --mode human --when before
ergora run checkpoint RUN_ID execute --mode auto

# 推进 --no-advance 启动的运行，或随时人工 STOP 任意未结束运行
ergora run advance RUN_ID --stream
ergora run stop RUN_ID --reason "操作者主动中止实验"
```

`start`、`advance` 与 `status` 的退出码与失败回报语义：

- **`start` 与 `advance`**：当返回结果中的运行状态为 `failed` 或 `expired` 时，无论使用 `--format json`（默认）还是 `--format human`，退出码均为 **`1`**；在 JSON 模式下 `stdout` 仍完整输出运行结果 JSON。启用 `--stream --stream-format human` 时，失败与过期事件还会在 `stderr` 附带长度受限且经清洗的 `error=...` 摘要。
- **`status`**：仅对已有运行做只读观测；只要成功读取到运行状态（无论 `--format json` 还是 `--format human`），即便该运行记录的状态为 `failed` 或 `expired`，退出码仍为 **`0`**。

## 4. 与模板监管者对话

如果不希望手动记忆子命令，可以直接与持久化的模板监管者（存储在 `$ERGORA_HOME/autopilot/sessions/`）用中文或英文对话，由它自动推进并在需要决策时主动提示：

```bash
ergora run chat --profile opt-train
```

也可以发送单轮非交互指令（加 `--json` 输出结构化 JSON 回执）：

```bash
ergora run chat --session sup-opt --profile opt-train -m "启动 优化显存占用" --json
```

在 `ergora ui terminal` 中，同一套持久化监管者会话同时支撑 `/autopilot <指令>` 命令、运行期间的 TUI 实时状态面板刷新，以及 `/goal` 目标锁定契约的跨重启持久化（通过 `--resume SESSION_ID` 自动恢复）。

常用监管者对话指令包括：`配置列表` / `profiles`、`使用配置 <名>` / `use profile <name>`、`读取配置 <路径>` / `load config <path>`、`保存配置 <名>` / `save profile <name>`、`启动 [目标]` / `start [goal]`、`继续` / `advance`、`需要我决策` / `status`、`在 <节点> 前暂停` / `pause [before|after] <node>`、`自动 <节点>` / `auto <node>`、`同意 <decision_id> [备注]` / `approve <decision_id> [note]`、`修改 <意见>` / `revise <note>`、`停止 [原因]` / `stop [reason]`、`取消 [原因]` / `abort [reason]`。

要通过编辑检查点放行当前待决卡片，请在命令末尾加上卡片显示的决策 ID，例如 `自动 flow/map <decision_id>`。调整未来的检查点可省略该参数。

## 5. Web 控制台 Autopilot 看板

本地 Web 控制台（`ergora ui web`，详见[本地 Web 控制台](console.md)）通过 `/api/autopilot/*` 暴露同一套 Autopilot 运行状态与监管者会话：

- **配置档、运行列表与实时详情**：管理已保存配置档（`/api/autopilot/profiles`），按项目启动或浏览 Autopilot 运行记录（`GET` / `POST /api/autopilot/runs`），并查看节点进度、并行分支状态与叶节点回执（`GET /api/autopilot/runs/{run_id}`）。
- **检查点审批卡片**：当运行暂停在叶节点检查点或 `final_accept` 时，界面展示带精确 `decision_id` CAS 校验的待决策卡片，支持一键提交 `approve`、`revise` 与 `abort`（`POST /api/autopilot/runs/{run_id}/decide`）。
- **运行中无阻塞控制**：继续推进待推进运行（`POST /api/autopilot/runs/{run_id}/advance`）、按原运行身份动态切换叶节点或 `final_accept` 的 `human` / `auto` 检查点（`POST /api/autopilot/runs/{run_id}/checkpoint`），或在不阻塞运行中叶进程的情况下立即触发人工 `STOP`（`POST /api/autopilot/runs/{run_id}/stop`）。 向 advance 端点提交 `{"retry_failed":true}` 可重试符合条件的失败叶节点。
- **监管者对话面板**：直接在浏览器中与中英双语持久化监管者交互（`GET /api/autopilot/sessions`、`POST /api/autopilot/chat`），与 CLI 及 TUI 共享同一会话与运行状态。
- **探索路径轨迹面板**：在运行详情中按需加载探索路径谱系、被拒候选、失败尝试、审查结论、备选方案、外部等待、预算扣减、重试与探索计数及遥测覆盖率（由只读端点 `GET /api/autopilot/trajectories` 与 `GET /api/autopilot/runs/{run_id}/trajectory` 提供）；切换运行或运行围栏更新时会自动失效旧视图。可使用 `ergora exp trajectories --html FILE` 导出离线静态 HTML 面板（受截断时会显式标注部分窗口），或使用 `ergora exp telemetry --window 50 --json` 查看五类被动遥测汇总。

所有写入类 `/api/autopilot/*` 请求均沿用控制台同源校验与 `X-Ergora-Request: 1` 安全护栏。如需执行可复现 wheel 构建并完成无硬链接的本地或 SSH 发布核验（`UV_LINK_MODE=copy`、`MULTI_NLINK=0`、隔离 `python -I` 下的 `site-packages` 来源与 wheel `RECORD` 校验、`ergora doctor` 及向可写 `--home` 动态安装预设），请参阅[升级指南](../install/upgrades.md)并运行 `python3 scripts/ci/release_deploy.py --build --install-local`（可按需附加 `--ssh TARGET` 使用 OpenSSH SFTP 私有暂存；构建需 `git` 及 `build`/`setuptools`/`wheel`，部署需 `uv` 与可写状态目录）。

## 6. 提案到执行的交接桥接与实测证据回流

导出已接受的提案，将交接标识交给接收项目。授权工作完成后附上证据，再核验返回的证据包路径。

```bash
ergora run handoff export RUN_ID --kind training-experiment
ergora run handoff list RUN_ID
ergora run handoff inspect RUN_ID HANDOFF_ID
ergora run handoff attach-evidence RUN_ID HANDOFF_ID \
  --evidence-file ./artifacts/paired-ab-report.json --correctness passed
ergora run handoff verify PACKET_PATH
```

开发提案使用 `--kind development-work`。命令返回 JSON，`verify` 在证据包过期或不匹配时退出码为 1。`--correctness passed` 记录操作者声明。可信执行证据仍以正式执行器的原验收回执为准。

CLI 使用以下 `ergora.autopilot.handoff` API。

1. **导出密码学绑定的执行交接单（`export_execution_handoff`）**：
   - 仅接受已进入验收通过终态的运行（`status == "completed"` 且具备匹配的验收通过 `acceptance_report`）；对 `awaiting_acceptance`、`aborted`、`stopped`、`running` 与 `needs_reconciliation` 均严格 fail-closed 拒收。
   - 重新核验磁盘上的冻结工作流清单，并通过 `agent_runs.inspect_run` 逐一复核每个叶节点磁盘 `result.json` 的真实 SHA-256；任意回执缺失、被篡改或被替换为符号链接时立即拒收。
   - 支持两种显式目标类型，且始终硬锁 **`execution_authorized: false`**：
     - `training-experiment` 交接包绑定已接受的运行、冻结清单、已核验的叶回执、拟用负载与预算。其 `experiment.json` 草案记录 `contract_approved: false`。基准作业须单独授权。[有界轮次](../training/controllers.md)
     - `development-work` 交接单绑定运行 ID、经核验的规划、契约及审查回执、仓内相对路径 `allowed_paths`、验收标准与约束。操作者通过项目自身的开发流程准备任务草稿并授权执行。Ergora 可收集独立审查材料并运行已登记的候选检查。[审查材料](../review/materials.md) · [候选检查](../development/run-and-recover.md#对已导出候选运行已登记的固定检查)
   - 以原子方式将不可变规范 JSON 交接单及 `handoff_sha256` 写入 `$ERGORA_HOME/autopilot/runs/<run_id>/handoffs/<handoff_id>.json`（可选同步导出到经校验的 `output_dir/handoff.json`）。读取时通过 `list_handoffs` 与 `inspect_handoff` 强制校验路径安全与摘要完整性。

2. **挂载实测执行证据并回流下一轮（`attach_execution_evidence` / `verify_evidence_packet`）**：
   - 当操作者通过相应的训练流程或项目自身的开发流程执行并验证工作后，构造 `EvidenceSubmission(evidence_files=..., correctness_passed=..., metrics=..., summary=...)` 并调用 `attach_execution_evidence(state, run_id, handoff_id, submission)`，挂载真实产出的普通证据文件（整条祖先路径均禁止符号链接、单文件 `<= 4 MiB`、数量有上限）与有限 JSON `metrics`。
   - 每个证据回传包及其 `next_round_inputs["extra"]` 均显式标注 `"evidence_trust_level": "operator_attestation"` 与 `"operator_attestation": {"correctness_passed": ..., "verified_by_training_readback": false, ...}`，诚实标明 `correctness_passed` 属于调用方人工声明，SHA-256 仅保证文件完整性而非独立训练执行器回读认证。
   - 在运行交接目录下原子写入不可变证据回传包 `evidence-<id>.json`，并产出可直接喂给 `ergora.autopilot.policy.profiles.normalize_config(...)` 与下一轮 Autopilot 的 `next_round_inputs`（其中 `context_files` 仅纳入仓内 UTF-8 相对路径，`extra` 精确绑定 `handoff_id`、`handoff_sha256`、`evidence_sha256`、`correctness_passed`、`evidence_trust_level`、`operator_attestation` 与 `metrics`）。
   - `verify_evidence_packet(packet_path)` 可独立复核证据包摘要、`next_round_inputs` 绑定关系，以及每个引用证据文件的磁盘 SHA-256 与非符号链接状态。

## 7. 安全与权限边界

- **配置与指标零密钥**：严禁在配置文件、已保存配置档或挂载的实测指标中写入密钥字段（如 `api_key`、`token`、`secret`、`password`、`authorization`）；同时拒绝 YAML 锚点/别名、非 JSON 原生类型、`NaN` / `Infinity` 非有限数值与符号链接路径。
- **上下文文件限仓内读取**：`inputs.task_file` 与 `inputs.context_files` 必须为仓库内普通相对路径，禁止 `..` 越界与中间符号链接。内联材料的上限为每文件 64 KiB、总计 256 KiB。获准读取的上下文超出内联限额时使用本次运行的制品句柄。
- **绝不静默扩权**：默认情况下，Autopilot 在只读叶准入下执行 Agent（优先 `task-mcp`，不支持时显式回退至 `text-only`）。若工作流进入申请工作区 `write` 或 `shell` 权限的叶节点而调用方未通过 `--workspace-dir` 在已批准的干净 Git 工作树上显式授权，Autopilot 会自动 fail-closed（`workspace_handoff_required`）并给出中止操作；仅在显式传入 `--workspace-dir` 后，才对声明的工作区执行叶授予 `workspace-task-mcp` 权限，同时保持规划与审查叶仍为只读。搜索需要[单独授权](../definitions/workflows/permissions.md)和任务 MCP。审查与盲提案节点始终离线。获授权的作业工具可以执行冻结的请求。包含 `choose-agent` 或 `verify-fixed-check` 节点的图会在启动前拒收，需改用 `ergora workflow plumbing run`。
- **交接权限**。导出包记录 `execution_authorized: false`。接收项目依据自己的授权运行基准作业或候选检查。
- Autopilot 与模板监管者执行冻结的逐叶超时、整图运行时间、并发、轮数和检查点有效期限制。
- **运行中无阻塞控制与失联恢复**：`stop` 与 `checkpoint` 均在推进锁之外立即登记控制意图，不会被正在运行的叶进程阻塞；`stop` 通过 `stop_requested` 通知底层回收子进程（`stopping` → `stopped`）并永久禁止再次推进。每次派发后端前，Autopilot 会先持久化具体 `agent_run_id` 与 `input_digest`（`status: dispatched`）；若驱动进程异常失联，后续 `advance` 仅只读核验该原尝试，在状态未明时保留 `needs_reconciliation`，绝不盲目重复拉起第二个后端进程。

[有界轮次、作业授权与指标反馈](../training/controllers.md)

## 路由与恢复审查叶节点

`engineering-review` 的 `inputs.extra.review_scope` 与文件列表 `inputs.extra.scope` 分开设置。准入时冻结审查模式，每个审查叶节点都能在任务中看到该模式。

- 仅含审查者的工作流默认使用 `static-only`。日志缺失、未经核实的历史基准数据和合入前计划记入 `limitations` 或列为不阻断的 P2。对于验证声明，只有伪造回执，或变更或交接中明确声称当前提交已通过 CI 或集成审查且有证据证明该声明为假，才阻止通过。
- 使用 `verified-ci` 时，任何必需的验证或 CI 回执缺失或无法核实，或任何测试/CI 通过声明缺少当前精确候选的检查输出，审查者都须要求修改。

两种模式下的 P0/P1 都需要冻结仓库、锁定的依赖、语言语义或检查回执提供证据。仅凭本地代码的相似性无法判定外部平台、CI 服务或不可用运行时的实际行为。将这类疑问记入 `limitations`，并附一行验证命令。

只读并行审查默认采用工作流声明的并发上限，最多 8 个。工程审查默认可同时运行 4 个轴。可写工作流默认并发 2。显式上限优先。若实际隔离低于请求，准入诊断会显示 `isolation_degraded`。工作进程确认的降级可在运行状态中查看。

设置叶节点覆盖前，请先核对[审查档位](../review/invoke-and-aggregate.md#选择工程审查档位)。设置 `budget.max_concurrency: 2` 后，完整四轴工作流先派发 `architecture` 与 `correctness`，让两个默认提供方都能预热缓存，再派发 `code-quality` 与 `test-quality`。四项审查均为必需且相互独立。

每个审查者在 `artifacts.response` 字符串中返回含 `findings`、`evidence` 和 `limitations` 的 JSON 对象。`findings[].file` 使用不含 `repo/` 前缀的规范仓库相对路径（不得使用不透明的 `operator-evidence/...` URI），仅对非仓库材料包条目使用逻辑附件文件名或 `""`（行号为 `0`，显示在 `(general)` 下）。命令行的可读输出仅合并文件、行号、严重程度、摘要、修复建议和触发条件完全相同的问题，列出所有报告该问题的叶路径和运行 ID，并对格式错误的问题给出警告。每份原始裁决和摘要均独立保留。

在 `routing.node_overrides` 中按编译后的叶路径设置覆盖项。例如 `root/review: {backend: codex, model: YOUR_MODEL_ID}` 指定该叶的后端与模型。路径取自展开后的工作流，所选后端须支持该模型。

对于运行类型为 `review-leaves` 的预设，默认运行时限为 3,600 秒，空闲超时为 1,200 秒，轮数上限为一轮。使用 `ergora run start CONFIG --review-packet DIR`，其中目录须包含 `packet.json`。它是 `ergora review prepare` 的输出目录，或 `ergora review collect` 输出下的 `material/` 子目录。自动驾驶核验材料包摘要，并按上述证据容量限制冻结需求、证据与差异。系统还冻结每个选定的未改动上下文文件的正文，并在索引中记录路径、修订、SHA-256 和附件名。要冻结材料包 head 对应的本地 Git 提交，请在 `CONFIG --review-packet DIR` 之后附加 `--repo-view`。若放在 `CONFIG` 之前，请用 `--repo-view=packet-head` 显式指定选项值。配置文件可用 `inputs: {repo_view: {commit: packet-head}}` 请求相同视图。也可用 `--repo-view COMMIT` 直接指定本地提交的完整 OID。在 PR 审查中，只要已提交的普通文件树在仓库视图上限内（至多 4,096 个文件、128 MiB，不含符号链接与子模块），请保持省略 `inputs.repo_view.paths`；若超出上限，请在该上限内将 `paths` 设得足够宽以涵盖相关的源码、配置和脚本目录，不要仅将 `repo_view` 限缩到差异相邻目录，以便只读审查者通过 `grep` 检索跨目录同类实现与协议字面量。

审查者可能已完成调用，但回复未通过校验。最终验收时若出现 `review_contract_gap`，请查看 `review_contract_diagnostic`。JSON 语法错误会给出行号、列号、字符偏移和转义后的摘录。若回复仅包了一层代码围栏，或正文使用了字面量 `\xHH`，可读状态和独立报告可能显示 `[recovered preview — malformed JSON; non-authorizing]`。预览不提供问题 ID，不能批准审查，也不能清除已有阻断项。

决策卡提供 `retry` 时，使用卡片上的决策 ID。系统重新核对原始回执，只在本轮重试相关只读审查者。已完成的同级节点保留原回执，运行继续使用剩余预算。每个已完成的节点都要有可持久核验的原生回执。由所有者管理时钟、存在其他完整性错误，或已保留的下游节点依赖这份回复时，无法采用此方式重试。

若重试遇到服务商配额耗尽，可用新的决策卡授权切换后端。再次派发时保留原诊断。回放会按每次派发时生效的授权逐一核验后端。

```sh
ergora run status RUN_ID --format human
ergora run decide RUN_ID retry --decision-id DECISION_ID
```

只读 Agent 叶节点失败后，使用 `ergora run advance RUN_ID --retry-failed` 为符合条件的叶节点重新分配超时窗口。新窗口以剩余运行时间为上限，已完成的同级节点保留原回执。部分完成的审查仍为未完成。 审计完整且能确认工作区必读内容存在缺口时，宿主记录 `incomplete_evidence_delivery`。审计缺失或被篡改时，运行进入 `needs_reconciliation`。

### 变更预算与中断恢复

开发循环可在 `inputs.extra.scope` 中声明路径前缀，在 `review_base` 中指定本地提交的完整 ID。宿主分别从本轮起点、初始基线和可选评审基线统计所有已提交的变化。范围声明仅说明工作意图，不过滤统计。

```yaml
inputs:
  extra:
    scope: [src/, tests/]
    slice_budget:
      warning:
        round: {files: 30}
    hard_constraints:
      slice:
        cumulative: {prod_changed: 1800}
```

可选范围为 `round`、`cumulative` 和 `mr`（需要 `review_base`）。按 `prod_changed`、`total_changed`、`files`、`patch_bytes` 的顺序，提示阈值默认为 600、1200、12、100000，警告阈值默认为 1500、2500、25、150000。任一项严格超限即触发。在 `slice_budget` 中直接写范围映射可覆盖提示阈值，也可用 `advisory` 和 `warning` 分别调整。补丁字节数包含二进制补丁和完整对象 ID。文本总行数不含无法统计的二进制行数。 纯重命名不计变更行数。重命名时发生的增删按目标路径的类别计入预算。

在工作区回执中查看 `change_metrics`。触发警告或违反硬性上限时，`ergora run status RUN_ID --json` 还会显示 `compaction_advisory`。只有显式硬性上限会阻止验收，包括相应指标无法测量的情况。不可拆分的工作可在最终验收时执行 `ergora run decide RUN_ID approve --waive-slice-budget "原因"`，决策记录会保存豁免原因。

审查时根据问题选择 `workspace/ws-*.md` 中的 Git 事实与命令执行记录。命令的标准输出和标准错误默认隐藏。将 `acceptance_command.expose_output` 设为 `true` 后，报告会在字节限额内显示这两项，并标记为不可信。单凭输出不能认证指标或消除阻塞项。在同一次审查中，可通过只读任务 MCP 列出 `workspace/evidence-<attempt>/` 或 `experiments/`，按不透明 ID 读取所需的原始字节。写入者的文件名和预览不出现在清单中，`notes/` 不授权。主机记录读取范围，仅显式要求完整摄取时才检查全量覆盖。

只读节点遇到暂时断流时，每轮可自动重试一次。结构化 JSON 格式有误时，`budget.max_retries` 默认允许一次格式修复。两种重试均沿用原截止时间。写入节点不会因格式错误自动重试。

驱动中断后执行 `advance RUN_ID`。确认写入进程已清理后，宿主可在剩余预算内封存干净提交或留存的证据文件。原尝试仍记为失败。采集不调用模型总结，也不执行回滚。显式重试写入节点前，请检查回执和外部操作。如果失败事件或运行状态中出现 `active_external_submission_warning`，请通过看门狗核对原作业。该提示仅反映失败时可见的状态，缺少提示不能证明清理完成。
