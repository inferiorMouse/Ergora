# 内置预设

[English](../../delivery/bundled-presets.md) · 简体中文 · [当前计划](../PLAN.md)

内置预设涵盖训练优化专家组、Stage-2 闭环训练优化、可选单轮盲提案优化分叉、Stage-2 闭环规划开发与可组合技能排障、正交工程审查、训练流程梳理、证据报告、优化报告以及 Stage-2 模板编写。

## 当前源码

运行 `ergora workflow install-preset training-optimization-fork` 安装可选单轮盲提案优化分叉预设（严格按需启用，`training-optimization-loop` 行为保持不变）。授予干净的 Git 工作区（`--workspace-dir`）后即可运行三节点闭环（`ergora-training-optimization-fork@1.0.2`，`runtime: optimization-loop`，`revise_from: root/calibrate`，并在目录中绑定默认闭合的 `leaf_projections`）。无工具盲提案节点（`root/propose`，`ergora-blind-optimization-proposer@1.0.0`，`gemini-4-neon-xhigh`，强制 `text-only`，`permissions: {read: ["definitions"], write: [], shell: false, network: []}`，锁定为 `blind_problem_brief`）仅接收宿主投影的 Problem Brief（`objective`、`hard_constraints`、`measured_target`、`relevant_physics_summary`），无法接触现任参数、工作区文件或历史回执。单写者校准执行节点（`root/calibrate`，`ergora-optimization-executor@1.0.3`，`codex` `gpt-6.3-astra` `high`，`workspace-task-mcp`，`lead_calibration`）结合完整仓库、现任配置/回执与盲提案结果，按 `skills/ergora-optimization-fork/SKILL.md` 执行（启动前声明最小预热后样本数与总墙钟上限；超时未达样本数时记录 `inconclusive` 并原样保留现任版本；止损判定仅在同有效负载实测可回收关键路径重算时间且提案未声明其他补偿收益时生效；同有效负载对比；以不可变本地 Git ref 保留现任与备选提交）。必需的只读测量审查节点（`root/review`，`ergora-measurement-reviewer@2.0.12`，`gemini-4-neon-xhigh`，`task-mcp`，锁定为 `reviewer_factual_manifest`）在剥离作者叙述后，对照宿主捕获的 `workspace/ws-*.md` 独立核验分叉契约与实测证据。

运行 `ergora workflow install-preset template-forge` 安装模板编写预设。授予干净的 Git 工作区（`--workspace-dir`），提供调用方任务与参考资料，即可启动闭环（`revise_from: root/author-and-pack`）。工作区编写节点（`ergora-template-author@2.0.0`，`workspace-task-mcp`）直接在工作区内调研、落盘、运行 `sync_presets.py` 与测试，并在 git 外的隔离目录执行缺陷用例与干净对照的真实对抗实验；必需的只读审查节点（`ergora-template-stress-auditor@2.0.0`，`task-mcp`）核验宿主捕获的 `workspace/ws-*.md` 回执、代码差异、同步/测试输出与对抗实测证据后返回 `result.decision`。外部评估方负责最终评分与晋升。

当前根定义 `ergora-template-forge@2.0.0` 在 `skills/ergora-template-forge/SKILL.md` 中保存共享方法，采用 262,144 字节材料上限与 `workspace-loop` 运行时默认预算。实际模型效果与晋升需使用冻结的评估集另行验证。

运行 `ergora workflow install-preset dev-loop` 安装规划与开发预设。授予干净的 Git 工作区（`--workspace-dir`）并提供任务，即可启动闭环（`ergora-dev-loop@1.0.6`，`revise_from: root/develop`，采用 `workspace-loop` 运行时默认预算与 262,144 字节材料上限）。工作区开发节点（`ergora-dev-implementer@1.0.3`，`codex` `gpt-6.3-astra` `high`，`workspace-task-mcp`，挂载共享技能 `ergora-dev-refactor` 及内置技能 `ergora-dev-implementer`）从真实调用链动态规划，完成单源最小切片与真实调用方 RED->GREEN 测试（或按要求执行只诊断模式），干净提交并将提交后带 HEAD 戳的验证回执写入 `$ERGORA_ROUND_EVIDENCE_DIR`；必需的只读审查节点（`ergora-dev-reviewer@1.0.5`，`gemini-4-neon-xhigh`，`task-mcp`）核验宿主捕获的 `workspace/ws-*.md` 与 `round_end_head` 自动冻结的 `repo/` 视图（含未改动文件跨仓查重、HEAD 戳一致、失败路径与回滚安全以及干净工作区）后返回 `result.decision`（`approve` 或 `request-changes`）。需要前置只读诊断与假设规划的根因排障任务，优先使用三叶预设 `troubleshoot-loop`（`ergora-troubleshoot-loop@1.0.0`，`revise_from: root/develop`）：`root/diagnose`（`ergora-root-cause-diagnostician@1.0.0`，`gemini-4-neon-xhigh`，`task-mcp` 并自动冻结基线 `repo/` 视图）先做只读排查、列出竞争假设与最小判别探针/RED 复现计划，再由 `root/develop`（`ergora-dev-implementer@1.0.3`，`codex` `gpt-6.3-astra` `high`，`workspace-task-mcp`）执行复现与修复，最后由 `root/review`（`ergora-dev-reviewer@1.0.5`，`gemini-4-neon-xhigh`，`task-mcp`）独立核验；三叶自动继承共享技能 `ergora-root-cause-diagnosis`。也可继续在 `dev-loop` 中通过 `--leaf-skill` 按需挂载 `ergora-root-cause-diagnosis`。

此前基线验证记录（`template-forge@1.0.4`）：预设、模型切换、架构边界与仓库治理四组源码测试共 144 项全部通过；从本地构建的 wheel 连续安装两次预设，所得依赖闭包摘要均与源码一致。

### 逐叶超时授权

配置可以为单个叶节点或工作流子树指定空闲超时与硬时限。准入阶段分别冻结两个值及其来源。按预设名或已安装根工作流标识启动正交审查时，默认空闲超时均为 1,200 秒，硬时限均为 3,600 秒。

Linux 测试在同一批次运行四个独立的原生审查进程。两秒硬时限与一秒空闲时限分别生成了对应的超时回执，另外两个审查进程正常完成。中断导致最短的原始预约过期后，恢复流程仍派发了其余有效预约。作业测试核对了提交时的意图时限，以及提交前耗尽截止时间的来源。

超时、自动驾驶和仓库治理三组测试共 268 项，全部通过，其中逐叶超时测试 32 项。另有 16 项所有者预约测试和 12 项工作流工具生命周期测试通过。Ruff、仓库复杂度与公开内容检查通过，顶层包依赖环数为零。Pyright 检查生产代码和变更测试时错误数为零。检查全部源码与测试时，其他测试文件中仍有与父版本相同的 32 项诊断。

### 同步内置定义

在源码目录运行 `PYTHONPATH=src python scripts/dev/sync_presets.py --check` 可查看失效的引用，使用 `--write` 可应用差异。工具将完整资源包与 Git HEAD 对比，对仍沿用已发布版本的变更定义递增补丁版本号，再更新依赖引用及目录摘要。可通过 `--root DIR` 指定待检查副本，通过 `--baseline DIR` 指定已完成同步的发布树作为基准。

在副本中修改共享优化证据技能后，七个智能体、四个子工作流和一个根工作流得到更新。六项预设均可与已发布版本共存。按旧专家工作流根查询仍可取得原始覆盖声明，第二次写入的字节数为零。

存储、证据、组合、架构和定义相关测试共通过 1,000 项，跳过两项。原生会话与存储标识测试核对了固定的 Unicode 摘要、字节上限及非有限数值的拒绝行为。Ruff 和全量源码 Pyright 检查均已通过。最初的 Linux Pyright 检查在测试夹具中报告了 32 项诊断。Windows 取消操作夹具也通过了针对 Windows 的静态检查。

最终的预设、智能体、审查材料包、标识及仓库治理测试共通过 369 项，跳过八项。此前有两次运行在夹具记录子进程 PID 之前耗尽一秒原生启动时限。最终运行使用已填充的 Python 字节码缓存，沿用原时限。另一次预设测试在清理临时目录时遇到文件系统忙，随后单独重跑通过。

### 审查恢复与源码证据

重试在运行锁内核对原始项目、尝试标识、输入摘要和失败终态。一个叶节点失败后，其余独立的只读审查节点可继续完成。尝试总耗时计入重试前已记录的失败。任务 MCP 预检诊断保留失败协议步骤和嵌套传输错误。

材料包从候选提交中读取上下文。若文件已删除，则读取对照提交。摘要记录来源版本、路径、附件和摘要值。日志保留原始字节和未经验证的状态。日志声明的 HEAD 与准入提交不符时，准入报告给出警告。

流程图根版本升至 1.1.4，正交审查根版本升至 1.0.5。流程分析节点收到机器可读的输出格式。审查节点可提供结构化发现，由 CLI 分组展示。新编译的操作员输入会标明工作流端口执行情况由宿主提供。

复读三个已封存的材料包后，显式上下文文件和三份原始日志的字节均与原件一致。只有声明其他提交的日志触发了 HEAD 警告。一次运行共尝试五次，计入超时后，日志累计耗时为 403,780 毫秒，四个成功输出耗时合计为 253,726 毫秒。

选定的十组源码测试共 832 项，全部通过。另行运行的组合调用、文档、事件读取和平台检查通过 262 项，跳过五项原生 Windows 测试。安装、预览并冻结流程图后得到的清单与更新后的演示一致，三项终端演示测试均通过。独立审查核对了重试隔离、归档输入身份及两种材料包传输方式。修订提示词对真实模型召回率的影响仍待测量。

Ruff 及仓库指定的复杂度检查均通过。Pyright 检查生产代码和改动过的测试，错误数为零。将同一组复杂度规则扩展到全部 Python 源码和测试时，已有问题从基线的 508 项降至 507 项。架构检查确认顶层包环边数和跨包私有导入数均为零。

### 此前的专家工作流测量

专家工作流根从 1.0.2 升至 1.0.3。按各根发布的权限和限额编译，七个叶节点的静态材料从 75,563 字节降至 55,869 字节。训练流程梳理从 10,236 降至 6,944 字节，证据报告从 9,012 降至 6,196 字节，优化报告从 24,430 降至 18,303 字节。目录为每个归档的专家工作流根保留原覆盖数据，供交接时核验。

11 个模块的 933 项源码测试全部通过，覆盖预设依赖冻结、任务 MCP、自动驾驶交接与恢复、仓库治理和架构检查。交接回归用例在读取期间用内容相同的新文件替换原文件，验证身份变化会被拒绝。12 个修改的 Python 文件通过 Ruff 和 Pyright 检查。独立审查核对了暂存的实现和修正后的调度器中断测试。

## 此前的目录验证

预设与工作流包的 72 项测试全部通过，覆盖目录和 ZIP 文件向空库同步、拒绝受损的共享技能、训练专家的七个叶节点与子集选择，以及四个必需的工程审查分支。两个历史根都解析到原始覆盖数据，摘要为 `47d15f6f3c2f9b0d86700e2b202121bc00e907d556d2308cf2b5a5b14a73d502`。

本地构建并安装 wheel 后，五条目录记录以及 14 个智能体和九个工作流的完整摘要、文件清单和资源声明均与原版本一致。预训练和后训练审查技能分别保存在独立目录中。独立审查还从原始资源包重建了直接和嵌套的候选检查节点，核对了原始任务输入和读取权限范围。

Ruff 检查通过。Pyright 在修改的生产代码中未发现错误。在本次修改涉及的 Python 文件中，测试与测试夹具原有的诊断从父版本的 124 项降至 111 项。

在 52 个受影响及相关测试模块中，3,491 项不同的源码测试通过，15 项因平台或可选工具条件而跳过。部分测试首次遇到临时目录清理错误或原生进程超时，隔离重跑后通过。一秒时限的原生启动用例和 Temporal 并发验收用例在父版本上也出现过间歇性失败。重跑沿用原有时限和断言。
