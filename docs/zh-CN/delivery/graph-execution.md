# 图执行与实验操作

[English](../../delivery/graph-execution.md) · 简体中文 · [当前计划](../PLAN.md)

本记录描述下列修订中的实现和检查。当前作业与图执行接口见[模块地图](../architecture/module-map.md)。

## 审查容错

[审查指南](../review/invoke-and-aggregate.md#复核既有异议)说明材料包标识、审查者归属与联合裁决。编译时，各响应合同仅绑定到声明它的工作流直属 Agent。单维度审查可省略维度，P2 问题可省略修复建议。新材料包可为同一次提交补充证据。

[恢复指南](../operations/autopilot.md#路由与恢复审查叶节点)区分格式错误的回复与调用失败。命令行和独立报告可预览带代码围栏或正文中有无效字节转义的内容。只有通过校验的原始回复能生成带字节区间的账本记录。同轮重试保留正常同级节点、已审计的决策和剩余时间预算。回放核验每次被替代的尝试，包括选择性修改后沿用的尝试。

精确位置提示列出仍然生效的阻断问题。操作人逐一指定问题标识。系统先核验原回执，再展开为逐条裁决。批准运行时保留各项独立审查结论。命令行、运行列表、监督者、终端界面、网页控制台和交接视图分别显示审查结果与运行状态。封存的交接记录和验收报告均未增加结果展示字段。

重试清除决策卡之前，协调器按保存的运行版本核对日志中的派发次数、原始派发与完成记录，以及保留的尝试标识。驱动器若读到新版本，会在派发前重新核验运行状态。同轮替换审查回复只能使用原生执行器。

配额、时间预算或传输中断时，系统保留待重试的审查诊断。替代尝试失败后，重试该失败会更新诊断，叶节点完成后清除诊断。

驱动器退出后，恢复流程在同一事务中提交节点的完成状态、移除在途记录并写入完成事件。自动验收前，调度器回放审查日志。重新加锁时，调度器核对按顺序排列的事件和完整原生 Agent 记录的规范化 SHA-256 摘要，覆盖被替换的尝试。

故障视图在人工检查点暂停时和中止后均计入被替换的尝试。回放时，系统将沿用尝试的派发和完成记录与原轮次、输入、输出及审查结论逐一核对。若修改或回滚中断重试，协调器、故障视图和交接读取流程都会核对部分轮次归档中的待执行节点、检查点和开启下一轮的决策。

执行中止以外的决策，或因修改检查点而解除暂停前，协调器会核验工程审查的决策日志，即使保存的历史中没有重试记录。导出、查看和列出交接时，系统核验日志并重新读取被替换的审查回执，包括 Task MCP 作用域凭证。自动验收、人工验收、回执回放和状态视图都会核验所有受合同约束的 Agent 回复。只有审查者参与表决。若待决的最终验收卡与报告矛盾，状态视图不会显示审查已通过。

Linux 源码检查中，11 个测试套件的 987 项测试全部通过，另有 251 项涉及审查材料包、来源核验和恢复的测试通过。回归用例覆盖混合角色、恢复和事件发布中断、核验后修改原生记录或等长替换日志内容，以及两次替代尝试之间的修改或回滚。用例使用本地命令模拟供应商。真实模型质量和平台适用性需另行验证。

## 分档工程审查

[审查档位指南](../review/invoke-and-aggregate.md#选择工程审查档位)说明三项控制。七个预设保留完整审查根工作流。配对和初筛工作流共用工程审查响应合同。完整审查默认直接调度四名专家。显式开启初筛时，初筛审查者使用 `gemini-4-neon-xhigh`，推理强度和调用下限均为 `xhigh`。实现者在交接前记录自查结果。冻结材料包排在审查事实清单前。

本地模型替身已覆盖提前停止、阻断项移交、实际调度维度的模型轮换、跨轮沿用、回执篡改和交接回放。使用五个 pytest 工作进程执行所选九组 Linux 源码测试，761 项全部通过，含 30 项档位及生命周期测试。架构检查未发现目录或模块环。完整 Pyright、Ruff、预设同步和双语代码地图检查均已通过。此前的自动初筛策略曾用新增 501 行的 Git 变更验证准入，自动选择、关闭初筛、指定小档位分别选中五名、四名和两名审查者。真实服务的审查质量、延迟和提示缓存收益尚未实测。

基线在完整 Pyright 检查中出现 80 条诊断。安装缺失的可选依赖并修正测试数据类型后已清零，检查门槛保持不变。首轮回归发现三处测试数据缺少审查者身份或角色，修正后继续验证相同的归属和交接规则。独立复核发现了补丁正文被误当作文件头、初筛阻断项缺少接收维度、专家重复调度和修订后历史尝试遗漏等问题，均已修复。

变基到第 8A 步（`6e1b3bf5`）后，完整、配对和初筛工作流编译出的 11 个 Agent 叶节点均绑定 `engineering-review-v1`，报告作者仍绑定 `evidence-report-v1`。初筛工作流中的四个专家引用与完整工作流的版本和摘要一致。预设同步、双语代码地图、Ruff 和 Pyright 均通过。合并后英文计划比 16,000 字节的上限多出 160 字节，精简双语计划后大小检查通过。

### R3 签核修复

独立报告按编译根工作流的 ID、版本和摘要匹配内置目录。紧凑审查接受规范维度，拒绝配对叶节点名。测试分支沿用内置 ID 和版本，仅摘要不同。问题移交后，终端处置行标明原审查者、维度和运行 ID。单个维度包含未配对的代理码点时，其他有效问题仍能正常显示。

准入时禁止将工程审查响应作为度量反馈，并防止初筛跳过修订所需的来源或目标。定向复核保留修订目标，回放时将循环路由与原始准入记录核对。

恢复时遍历全部已完成叶节点，重新计算游标。审批标记必须匹配相应节点和结果的审批记录。回归测试覆盖游标越过初筛、无审批记录的批准标记及将执行前批准改为执行后批准的情形。下一轮才生效的检查点编辑不会影响已被下游使用的结果。

两次初始回归共复现 12 项失败，另有 5 项通过。首轮聚焦复测通过 51 项，Ruff 指出一处测试条件表达式问题。复用完整审查者集合后，52 项聚焦检查全部通过。

使用五个工作进程执行所选九组 Linux 源码测试，1,282 项全部通过，无跳过。预设同步、双语代码地图、Ruff 和空白检查均通过。Pyright 报告零错误、零警告。模块、目录和包依赖均无环，跨包私有导入为零。治理基线保持不变。真实服务性能仍待实测。

#### R3 同类检查

三组搜索分别命中 24 行报告身份、回执与显示逻辑，32 行检查点、决策与恢复逻辑，以及 84 行循环控制、拓扑与定向选择逻辑。补充检查通过 23 项审查、网页检查点、度量反馈与路由选择用例，另通过 3 项存储与恢复用例。以上计数与聚焦及集成测试有重叠。

独立报告仍要求叶节点直接使用根任务输入，依赖初筛的专家不能单独运行。补位调度、恢复和已完成节点的检查点编辑现已共用执行后审批判断。

```sh
git grep -nE 'interpret_leaf\(|findings\.engineering_leaf\(|findings\.triaged\(|tiering\.bundled\(|display_sources\(|_finding_leaf_label\(|displayable\(|review_requests\.report\(' -- 'src/ergora/*.py'
git grep -nE 'after_approved_round|needs_after_checkpoint\(|sync_cursor\(|_pending_after\(|checkpoint_scope\(|verify_decision_history\(' -- src/ergora/autopilot
git grep -nE 'feedback_node|revise_from|revise_routes|control_bindings\(|targeted_plan\(' -- src/ergora/autopilot src/ergora/definitions/graph_contracts.py
```

### R2 交换维度复核修复

首次针对性测试通过 80 项，失败 14 项，复现了两种检查点配置被跳过、两种配对审查升级失败和反馈节点被遗漏的问题。新增恢复测试在初筛结果提交后中断运行。对 `after` 和 `both` 两种配置，恢复时先请求尚缺的批准，再进入最终验收，并保留原始尝试。开始修订时清除上一轮的停止原因。

只有历史中包含内置配对审查或初筛时，台账才为相应的内置审查轮次记录专家移交标记。修改 `tests/pyproject.toml` 后自动升级和修改测试后显式选择完整审查两条路径中，四名专家均用原始问题 ID 核实各自的阻断项。自定义审查者保留自己的维度、轮换和归属规则。准入与回放均保留循环反馈节点。预设和工作流 ID 的版本固定规则均拒绝冲突的选择。

复杂度检查发现档位选择和命令行分组超限。继承档位的选择和问题来源的格式化现由独立函数负责。针对性复测通过全部 96 项档位测试及两项治理检查。

首次运行十组测试通过 1,319 项，两项精确大小检查失败。每轮都记录标记会使完整审查多出两个 JSON 值。将标记限定于需要移交的历史后，保留了原始大小限制。

两项原始大小断言和全部 96 项档位测试一起通过。随后使用五个工作进程运行十组 Linux 源码测试，1,322 项全部通过，无跳过。Ruff、Pyright、预设同步、双语代码地图和空白字符检查均通过。模块、目录及包依赖均无环，跨包私有导入为零。治理基线保持不变。真实服务性能仍待实测。

#### R2 同类检查

以下检索分别命中 39 和 50 行。第一条对照实时结算、崩溃恢复、三种新轮次入口、调度、回执核验与交接。第二条对照完整、配对、初筛和自定义工作流的选择、轮换、提示词、台账回放与命令行展示。CLI 和 HTTP 的拒绝用例分别执行。扩轮和修订共用停止原因重置逻辑。未发现其他受影响的调用点。

```sh
git grep -nE 'triage_short_circuit\(|_settle_terminal_leaves\(|begin_next_round\(|feedback_node|active_manifest_leaves\(|_verify_manifest_leaf_binding\(|triage_rejected\(|_has_revision_producer\(' -- src/ergora/autopilot
git grep -nE 'TRIAGE_LEAF|COMPACT_LEAVES|ALLOWED_AXES_BY_LEAF_ID|effective_owner\(|blocker_owners\(|target_owners=|workflow_version|finding_sources|rotate_review_models\(' -- src/ergora/{autopilot,review,interfaces}
```

### R1 四维审查修复

首轮回归复现配置路径误判为测试、初筛维度无效、所有者验收不完整和扩轮时叶节点数量不匹配。首次治理检查发现五处新增复杂度超限。修复后，验收、所有者预约、修订和回放共用实际执行的叶节点集合。初筛结果提交后中断推进，恢复时保留原始回执并生成一项待决事项。故障视图先应用已核验的裁决，再统计未解决的阻断项。

沿用批准时核对冻结工作流摘要、审查者引用、响应合同和审查要求。指定叶节点技能、检查点或投影时必须执行该节点。Codex 和 Antigravity 命令替身捕获的 UTF-8 提示词从开头到最后一个材料包附件结束完全一致，随后才出现后端专属建议。这些检查未测量真实缓存效果。

首次集成验证发现两项大型台账测试失败。逐条观察重复记录身份信息，导致一轮数据超过 100,000 个 JSON 值的边界。现在每次运行仅在准入时绑定一次上一轮的清单合同。针对性复测通过两项原始大小断言及全部 76 项档位测试。

首次测试命令因缺少 `tests/test_tui.py` 未能收集用例。改用基线和 Linux CI 清单中的 `tests/test_ui_cli_tui.py` 后，五个工作进程运行 16 组源码测试，通过 2,019 项，跳过 8 项需要单独安装 ForgeKernel、Forge 或 mini-swe-agent 的测试。另行运行的 Autopilot 网页与控制台、归档、配额与来源核验测试通过 182 项。Ruff、Pyright、预设同步、双语代码地图和空白字符检查均通过。目录、模块和包依赖均无环，跨包私有导入为零。治理门槛未变。

#### R1 同类检查

以下检索分别命中 39 和 32 处，对照范围覆盖完整、配对和初筛工作流。准入、调度、结算、历史、所有者回执、观察和两种交接都遵循相同的选择校验。逐一对照命令行、HTTP、TUI、主管、事件流和控制台的决策及工作流标识。仅台账定义初筛路径。其余路径分类用于测试治理、清单统计和离线分析，不能授权沿用批准。保留原逻辑的调用点为 `slice_metrics.py:187`、`compaction_index.py:194,304,330`、`hotspots.py:430`、`hygiene.py:252–253,607,655`、`partitions.py:360` 和 `topology.py:556`。未发现其他调度或回放遗漏。

```sh
git grep -nE 'report_leaves\(|triage_short_circuited|skipped_by_triage|carried_review_axes|prior_review_contract|review_contract\(|root/triage' -- src/ergora/{autopilot,review,interfaces} src/ergora/data/console/autopilot.js
git grep -nE '_review_category\(|classify_change_path\(|head_changes\(|workflow_label\(|text_for_backend\(|select_targeted_re_review\(|active_manifest_leaves\(' -- src/ergora/{autopilot,review,interfaces}
```

### 同类检查

以下两条检索分别命中 13 和 10 处。对照完整、配对和初筛工作流后，调度、准入和交接统一核验省略的审查者。历史、故障和完成状态读取均核对实际执行的裁决。两种交接载荷保留原始审查字段。命令行、HTTP、配置文件和启动选项均支持三项控制。未发现遗留的同类问题。

```sh
rg -n 'verify_report_reviewer_verdicts\(|active_manifest_leaves\(|review_targeted_full|review_tier_selected|triage_short_circuit\(' src/ergora/{autopilot,review} -g '*.py'
rg -n 'REVIEW_OPTIONS|review_tier|triage_prepass|re_review_mode' src/ergora/{autopilot/{coordination/engine,policy/{_types,profiles}},interfaces/{terminal/autopilot_cli,http/autopilot_http}}.py
```

## 分类型故障托管

串行集成的 Linux 源码检查中，第 4C 步通过 565 项，第 5A 步通过 387 项并跳过 4 项 Windows 专用测试，第 5B-1 步通过 378 项。第 5B-2 步托管加固检查通过 39 项。回放测试在隔离范围内检查实际调用次数，文件目标保留签名快照，资源包保留导入路径。

集成复核补测了两项边界。缺少有效反馈的已完成运行不能证明质量问题已经解决。长路径资源包的 61,440 字节提案经评估后，首次回退超出 64 KiB。回退记录移除失效租约和重复的来源路径后，2,048 字节的理由可完整保存并随决策列表读回，原始签名回执可按摘要核验。

用稳定的 `kind` 和 `id` 选择目标。支持 `workflow`、`agent`、`skill` 和 `file`。资源包的原始树摘要须来自已准入的运行证据。将目录传给 `exp verify`，用多个 `--dep DIR` 提供尚未安装的依赖。每个阶段使用全新副本、`ERGORA_VERIFY_DEPS_DIR` 下的精确依赖和可写输出目录。签名清单保留空目录和可执行位。核验要求 Linux Landlock，核验程序应独立可信。批准和回退只更新本地托管记录。选择新定义前请查看返回的启用说明。

`exp assess` 核验实际调度与交付情况。声明的摘要和未读取的索引技能都不能证明使用。宿主代码需要运行时证据。等待人工批准的正常生产流程计入待定。生产者耗尽轮次后仍有必要评审异议，可能意味着未收敛。纯评审提出异议也可能是成功的结果。

对已核验的批准结果，可用 `ergora exp feedback RUN --project PROJECT --kind false_approval --defect-class missing_check --leaf root/audit --evidence-file regression.txt --summary "已复现回归"` 提交反馈。也可用 `--evidence-run RUN` 指定另一次已结算的运行，或用 `--evidence-commit SHA` 指定项目已有提交。操作者提供归因，宿主核验来源、结论和快照。两个不同运行可证明问题复现。补充证据或推进检查点后应重新检查。

`exp assess` 核实所选叶节点实际使用了候选后，即使目标故障发生在另一个叶节点，也会按同一故障族统计复发。例如，对 `root/write` 的改动可以针对 `root/audit` 的故障。其他叶节点的无关故障仍排除在外。等待验收时已核实的复发计入复发次数，等待本身不计为完成。若启动前耗尽运行时间预算，暂停期间和中止后，已完成的同级节点仍计入评估。经核实的预留前失败不产生尝试记录，已预留但未启动的尝试不计入使用次数。

追加备注、未解除暂停的检查点修改和宿主检查回执都保留原反馈。目标运行或证据运行因重试、进入新轮次或执行决策而推进后，旧反馈失效。此时可为同一观察提交新证据。只追加的反馈记录按全部存储行数计算上限。重复提交时会重新核验已存证据。用 Git 提交作为证据时，必须按项目仓库的哈希格式提供完整的小写对象 ID。

`exp verify` 在写入回放数据前检查依赖、原始摘要和回执大小。依赖包内的文件损坏时，`exp receipt` 和 `exp adopt --approve` 都会拒绝请求，修订号和选择保持不变。恢复原始字节后可继续使用同一份签名回执。项目技能与嵌入技能摘要相同时，需要修订父定义。导入项目技能时，源目录名必须与技能名一致。

仅按当前轮次判断操作者是否收紧了限制。85 毫秒内的自动提示只查询同一 SQLite 快照中的索引事件。需要核对原始回执或 Git 记录的质量问题，请用 `exp failures` 或 `exp inspect` 查看。

R4 本地九个测试文件共通过 616 项。五个故障与体验测试文件通过 149 项，Task MCP 通过 246 项，治理、架构和预设三个测试文件通过 221 项。故障测试包括原生评审重试，在重试前、恢复后及批准后核对结果、计时和提示词的哈希。配额耗尽触发取消时，测试在暂停和中止后核对同级节点的原始尝试 ID。回放使用本地提供方夹具。真实模型、原生 Windows 和原实验仓库仍待验证。

调度次数跨轮次累计。评估逐轮核对事件，区分预留前超时与已预留但未启动的尝试。传输重试若已调度，仍须遵守原截止时间。工作区写入节点只有在确认未启动且没有任何采集证据时，才可免交采集回执。配额耗尽后再次暂停或中止，已核验的尝试仍计入评估。未知的用量保持未知，不作为经验提取所需的重试成本。

工作流或其依赖无法启用时，启用说明会列出原因并省略配置。反馈证据和评审范围共用同一套 Git 提交核验。观察器每次读取只绑定一次冻结的叶节点。集成后的观察器按技能索引中的完整路径前缀，合并已完成和已中断尝试中实际读到内容的记录。

观察器读取不完整的节点记录时，另行复现了 R4 测试范围外的两项存储可靠性失败。修复期间，一次检查发现七种运行状态下的回执缺失诊断发生变化。恢复原诊断后重新执行了全部测试。

R5 本地十一个测试文件共通过 782 项。故障与体验测试通过 155 项，Task MCP 通过 246 项，治理、架构和预设通过 221 项，存储可靠性通过 51 项，工作区循环通过 109 项。测试使用本地提供方夹具。真实模型、原生 Windows 和原实验仓库仍待验证。

修复前，追加备注会改变反馈标识或导致读取失败，启动前超时会隐藏已完成的同级节点，两次被拒绝的核验还写入了五份多余数据。早期检查也发现隔离解释器导入的源码不一致，重试夹具缺少用量记录。测试环境已将隔离解释器绑定到当前源码，夹具补齐了用量事件。Ruff、扩展复杂度、Pyright、双语代码地图和预设同步检查均通过。SQLite 模式版本仍为 2。

R6 本地十二个测试文件共通过 848 项。故障与体验测试通过 160 项，Task MCP 通过 246 项，治理、架构和预设通过 221 项，存储可靠性通过 51 项，工作区循环通过 109 项，模式 B 通过 61 项。

叶节点重开后，观察器会核对当轮后续的暂停或同级节点失败记录。重试启动时间不足或主机拒绝写锁时，已完成的工作仍计入评估。主机拒绝必须与记录的错误一致，不能据此提取提供方故障经验。同轮重试覆盖旧尝试后，观察器仍逐次核验写入证据。未启动或因等待外部操作而挂起的尝试不得有最终报告、采集回执或结果日志。恢复后的写入节点负责采集挂起前留存的证据。

夹具变更曾导致三项模式 B 测试丢失用量数据，现已改为直接传入用量。评审通过时，工作区验收命令单独失败会产生 `quality_non_convergence` 并计入失败，命令通过则保持待验收状态。本地测试使用提供方夹具和主机的 Landlock ABI 1，当时生产验收命令要求 ABI 4。真实模型服务、原生 Windows 和原实验仓库仍待验证。

## 计划 A 第十轮

### 审查轮次存储

针对 `f4921551` 的交换模型复核确认第九轮十项问题均已解决，并提出七项修改。本次整改覆盖这七项。上一候选的 Autopilot 与交接全量测试通过 510 项，归档测试通过 63 项。

SQLite 的 `initial_context.prior_review` 和 `acceptance_report.review_ledger.rounds` 均按序为每轮保存一个 `review_round_blob` 引用。`review-rounds/round-<sha256>.json` 保存变更、元数据及每位审查人的 `review_entry_blob` 引用。审查结果保存在 `review-<sha256>.json`，两个裁决列表均以 `review_adjudication_blob` 引用同目录的 `adj-<sha256>.json`。同一次运行中相同内容共用文件。引用仅含 `schema_version`（1）、`storage`、`blob_relpath` 和 `blob_sha256`。写入方先同步归档再提交 SQLite。读取方拒绝内联轮次元数据，逐层校验路径、普通文件、规范字节和摘要。备份数据库时需保留运行目录。

每个文件单独受 2 MiB、64 层和 100,000 个 JSON 值的限制。叶节点核验时，计入推理强度、审查人身份和路由来源。证据字符串达 2 MiB 的响应，以及原含 96,017 个值、补齐元数据后超限的响应，均标记为 `review_contract_gap`。三位审查人各返回 750,000 字节证据且第四份响应格式错误时，`leaf_results` 未保留任何临时审查内容。三种情况均可在验收处重新打开并中止。

连续 20 轮、每轮 500 条路径时，SQLite 文档小于 16 KiB。四人审查共 108,201 个值，SQLite 在结算和批准后分别有 3,230 和 3,238 个值。三个候选连续复核时保留了 128 条裁决，理由共占 1,048,576 字节，批准后 SQLite 有 4,220 个值。复核提示保留裁决标识、处置、理由摘要值和 UTF-8 节选，理由和证据引用分别限 240 和 120 字节。`history_sha256` 仍绑定完整裁决。已有 64 条长裁决、剩余一项 P1 时，原审查人收到的简报小于 96 KiB，并核实了该阻塞项。

只有 STOP 延后严格轮次校验。活动驱动观察独立本地作业时，STOP 先记录 `stop_requested`，按原 UID 取消作业，再报告 `RoundHistoryError`。两种驱动状态下均通过调度入口替身验证了工具和工作区取消。另有三项原作业取消测试通过。交接与证据树超限时均未新增文件。证据测试放宽了更小的字段字节限制，以单独检验发布前的整树检查。

下表记录提交前的 Linux 源码测试，使用本地 Git、模拟提供方和测试沙箱策略。存储套件首次并发执行时通过 17 项，另有一项在 0.4 秒期限下未确认进程清理。表中采用原断言不变的单独重跑结果。各选集重叠，横线表示并行 pytest 未报告未选中数。测量命令另跑其中十项。合并前需单独验证已提交的候选。安装、生产隔离和托管 CI 不在本次证据范围内。

| 按命令顺序列出的 pytest 选集 | 通过 | 跳过 | 未选中 |
|---|---:|---:|---:|
| 治理、预设、材料包、指标、经验与共享用例 | 468 | 0 | 0 |
| RSI 策略与记忆 | 368 | 0 | 0 |
| Autopilot | 90 | 0 | — |
| 交接 | 44 | 0 | 138 |
| 存储与沙箱 | 18 | 0 | 35 |
| 安装 FastAPI 与 MCP 的检查点回滚 | 28 | 0 | 0 |
| 系统 Python 回滚，缺少 FastAPI（两项 HTTP 测试）和 MCP（一项交接测试） | 25 | 3 | 0 |
| 配额与来源核验 | 60 | 0 | 0 |
| 工作区试验、超时、产物和仓库视图 | 22 | 0 | — |
| Autopilot 与交接全量，包含上面两组筛选用例 | 515 | 0 | 0 |
| 轮次归档与恢复 | 69 | 0 | 0 |

```bash
source .venv-dev/bin/activate
PYTHONPATH=src python3 scripts/dev/sync_presets.py --check
python3 scripts/dev/gen_code_map.py --check
ruff check src/ tests/
ruff check --select C901,PLR0911,PLR0912,PLR0913,PLR0915 src/ergora/autopilot/{_admission,_incident_projection,_rounds,handoff,_handoff_receipts,_acceptance,_agent_receipts,_receipt_inputs,_completion,_decisions,_events,_provenance,_records,_resolution_signals,_scheduler,_store,_task_context,engine,slice_metrics}.py src/ergora/{development/review/ledger,improvement/lessons,evidence/workspace,interfaces/autopilot_cli}.py
ruff check --preview --select C901,PLR0911,PLR0912,PLR0913,PLR0915 src/ergora/autopilot/{_admission,_incident_projection,_rounds,handoff,_handoff_receipts,_acceptance,_agent_receipts,_receipt_inputs,_completion,_decisions,_events,_provenance,_records,_resolution_signals,_scheduler,_store,_task_context,engine,slice_metrics}.py src/ergora/{development/review/ledger,improvement/lessons,evidence/workspace,interfaces/autopilot_cli}.py
pyright src/ergora
PYTHONPATH=src python3 - <<'PY'
import json
from pathlib import Path
from runpy import run_path
sloc = run_path("tests/test_architecture_boundaries.py")["_sloc"]
caps = json.loads(Path("tests/architecture/sloc_ratchet.json").read_bytes())
names = "engine observer_input _agent_receipts _receipt_inputs _acceptance _completion _provenance _records _scheduler _rounds _store handoff _handoff_receipts _owner_receipts _task_context"
paths = [f"autopilot/{name}.py" for name in names.split()]
for path in paths + ["interfaces/autopilot_cli.py", "development/review/ledger.py", "improvement/lessons.py", "evidence/workspace.py"]:
    size = sloc((Path("src/ergora") / path).read_text())
    print(path, size, caps.get(path, 600))
    assert size <= caps.get(path, 600)
    if path == "autopilot/engine.py":
        assert size == 1682
    if path == "interfaces/autopilot_cli.py":
        assert size == 1190
    if path == "autopilot/_scheduler.py":
        assert size == 1937
print("docs/PLAN.md", Path("docs/PLAN.md").stat().st_size)
assert Path("docs/PLAN.md").stat().st_size <= 16000
PY
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_repo_governance.py tests/test_architecture_boundaries.py tests/test_presets.py tests/test_review_packets.py tests/test_slice_metrics_and_recovery.py tests/test_experience_lake_and_lessons.py tests/test_shared_cases.py
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_rsi_policy.py tests/test_memory.py
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_autopilot.py -k 'adjudicat or review or distill or decision or automatic_swap or compaction_advisory or fenced_run_writes'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_handoff.py -k 'engineering_review_ledger or adjudicat or rotat or swap or non_owner or decision_replay or owner_decision_journal or committed_revision'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_storage_reliability.py -k 'acceptance or sandbox or landlock'
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src /usr/bin/python3 -m pytest -q -rs -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src python3 -m pytest -q -n 4 tests/test_quota_pause_and_provenance.py
PYTHONPATH=src python3 -m pytest -q -n 4 tests/test_stage2_workspace_loop.py -k 'trial_review or invalid_trial or timeout or artifact or repo_view'
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_autopilot.py tests/test_autopilot_handoff.py
PYTHONPATH=src python3 -m pytest -q tests/test_round_offload.py
PYTHONPATH=src python3 -m pytest -q tests/test_external_operations.py -k stop_cancels_original_detached_job
PYTHONPATH=src python3 -m pytest -q --log-cli-level=INFO tests/test_autopilot_handoff.py -k 'engineering_review_ledger_large_followup'
python3 - <<'PY'
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
with TemporaryDirectory(dir=".pytest_cache") as site:
    subprocess.run(["mkdocs", "build", "--strict", "--site-dir", site], check=True)
    for page in ("index.html", "zh-CN/index.html"):
        assert (Path(site) / page).is_file()
assert not Path(site).exists()
PY
```

**Sibling Sweep** 验收报告是唯一有条件清理临时观测的入口，交接回执已无条件清理。逐项核对普通轮次、审查轮次、单人结果与裁决，发现轮次元数据仍内联，单人结果校验缺失。工具和工作区共用同一处提前退出。复核简报仅有一处复制完整裁决。双语基线各一处过期，两个发布入口均补齐拒绝测试。未发现其他同类遗漏。

```bash
git grep -nE 'review_observation|review_(round|entry|adjudication)_blob|_blob_bytes|check_document_tree|driver_is_active|refresh_(tool|workspace)_attempts|_brief_findings' -- src/ergora/autopilot src/ergora/development/review
git grep -nE '179 unchecked|43 个文件中 179|178 unchecked|42 个文件中 178|Autopilot (handoff|evidence packet) exceeds' -- docs/*/bundled-presets.md docs/zh-CN/delivery/bundled-presets.md tests
```

### 第十轮复核前的结果

在 `f4921551` 中，轮次元数据仍内联。108,201 个值的用例在结算和批准后分别有 3,422 和 3,430 个 SQLite 值，128 条裁决的用例在批准后有 4,540 个值。99,901 个值的用例生成含 487 个值的交接文件。该版本的测试曾因模拟审查人改名后仍使用旧轴名而失败，修正响应后通过。

### 第九轮结果

在 `9801d155` 中，整轮归档通过了 Autopilot 与交接全量 505 项、归档测试 42 项。每条处置仅含一个引用时，SQLite 记录在结算和批准后分别有 3,236 和 3,244 个值。轮换复核确认第八轮 11 个问题全部解决，并报告了上文涉及的五个不同缺陷。

### 第八轮修复与验证

在 `62a56790` 中，每个问题含 23 条引用的用例达到 99,806 个值。增加 97 条引用后，等待验收时恰好有 100,000 个值，再增加一条便因达到 100,002 个值而被拒绝。当时的检查止于最终决策前。随后的评审发现批准、中止、所有者回执、人工叶节点检查点、实测采纳和异议路径存在遗漏。当时的十组选集包括 Autopilot 与交接全量 502 项。

## 项目技能与审查轮换

### 第 4 步第三轮整改

本地回归测试复现了回执核验接受改动后的已完成输出和中断空输出、停止或放弃后技能读取丢失、热点快照目录冲突、有效技能被淘汰和命令行错误格式选择不当。即使没有可选读取，回放也核对已保存的输出摘要。替代提供方分别在封存前返回错误的读取结果和不匹配的嵌套会话标识。写入者缺少最终采集记录时，事件仍标为不完整，并保留已认证的读取。

准入时复制热点绑定，同步快照父目录，并按完整摘要在运行内复用快照。单个技能树先检查上限，再预留共享容量。启动报错通过公开的命令选项接口采用最后指定的流格式。

本地 Linux 源码验证通过了十个套件的全部 931 例。额外检查在隔离的提供方配置下确认，包含 501 个目录的技能与嵌套 33 层的回归用例一样，均未挤掉四个审查者的有效技能。代码索引、预设同步、Ruff、Pyright 和公开内容检查通过。两项既有时间授权复杂度豁免和测试卫生基线保持不变。提供方使用本地替代实现，尚未验证托管 CI 和部署。

#### 同类排查

对照全部七个后端在完成、拒绝、失败和等待时的处理，仅 Antigravity 核验原生读取输出。`agents/runs.py:129` 在持久化前检查覆盖。四种工作流工具中只有 `review.hotspots` 保存审查材料包快照。索引和直接加载的技能采用与 `definitions/workflows.py:611`、`:628` 相同的树限制。显式固定的无效树仍报错。命令行启动和补全共用选项参数解析，未发现其他受影响的同类路径。

```bash
rg -n 'delivered_task_mcp_read_digests|verify_task_mcp_receipt\(|verified_failed_reads\(|interrupted_reads\(|_project_index_reads\(|_capture_expected\(' src/ergora/{agents,autopilot}
rg -n 'snapshot=|review\.hotspots|drop_last\(|max_directories=500, max_depth=32|_structured_start\(|completion\._|_consume_option_arguments\(' src/ergora/{autopilot,agents,development,definitions,interfaces}
```

### 第 4 步第二轮整改

任务 MCP 统一核验派发身份、输入清单、授权、预检和原生审计。完成的调用仍须覆盖全部必读内容。Antigravity 中断时只计入已完整交付的读取，利用已有的输出摘要检测退出后的改动。观察器先合并认证读取，再判断经验是否可用，覆盖人工验收与外部等待。

首次工作区暂停测试发现，写入者仍持有预留时尚无最终采集记录。观察器继续核验已有记录，在暂停和重新派发期间允许采集尚未完成。测试覆盖原操作的人工确认、恢复后不重读和最终验收。本地替代提供方还覆盖初始化前退出、交付前退出、末行截断，以及重试前后改动输出记录。

准入固定规范化的后端允许列表，并在运行目录中保留热点分析所用的原始材料包。自动技能按优先级预留共享容量，淘汰时立即清理旧暂存目录。首次容量修改丢失了具体文件的错误信息，恢复后工作流包测试全部 40 例通过。集成复核补充了跨叶优先级、恢复执行中的写入者和参数解析报错时的缩写选项检查。

本地 Linux 源码验证通过了 14 个套件共 1,301 例，其中自动驾驶 350 例、可选引用 25 例、任务 MCP 246 例、配额 62 例、治理与架构 129 例。三个并行测试进程清理旧临时目录时产生警告。分配独立临时目录后，相关 257 例再次通过且无警告。临时提供可选终端依赖后，另有 11 个命令补全用例通过。双语代码索引、预设同步、Ruff、Pyright 和公开内容检查通过。测试卫生基线未变。回执核验消除了四项复杂度问题，剩余两项时间授权豁免对应的函数均未改动。未验证真实提供方、托管 CI 和部署。

#### 同类排查

对照全部七个智能体后端和七个预设根、已完成和中断的任务 MCP 读取、实时及恢复的作业、索引与直接加载、两种清单遍历模式，以及命令行、配置档和 HTTP 准入。只有 Antigravity 核对原生输出摘要。修复覆盖暂停的尝试、配额回退、整树淘汰和延后执行的热点分析。`definitions/bundles.py:503` 的独立定义修订流程在遍历前拒绝无效目录改动，不参与自动技能重试。

```bash
rg -n 'delivered_task_mcp_read_digests|optional_reads\(|verify_task_mcp_receipt\(|external_wait_recorded|_project_index_reads|_require_result\(' src/ergora/{agents,autopilot}
rg -n 'allowed_backends|control_bindings\(|BundleCapacityError|bundle exceeds|drop_last\(|packet\.json|review\.hotspots|_structured_start|_set_active\(' src/ergora/{autopilot,definitions,development,interfaces,storage}
```

### 第 4 步首轮整改

项目技能拒绝未知文件头字段，缺少激活方式的已有版本默认进入索引。启停命令均可校验修订号。准入按不同技能树计算完整清单容量，限制每个智能体的后端，仅对可并行的只读审查提高默认并发。HTTP 复审接受内联材料包。本地作业失败与恢复时保留执行隔离证据。

首次回归暴露了空文件读取、审查默认后端不可用两处旧断言。必读附件缺失时，经验计量要求也会遮蔽已认证的读取。观察器现独立核验冻结作用域、审计身份和实际交付字节。集成复核补上了提供方在终态前退出及外部等待的路径。原生替代提供方覆盖了失败、重试不重读、审计和作用域篡改，以及第二个未读技能。成功调用仍须完整覆盖必读内容。

本地 Linux 源码验证通过 14 个套件共 1,276 例，其中自动驾驶 345 例、任务 MCP 246 例、技能评估 163 例、治理与架构 129 例。另有 23 个外部等待用例通过。双语代码索引、预设同步、Ruff、复杂度、Pyright 和公开内容检查通过。尚未验证托管 CI、部署与真实推理。

#### 同类排查

以下两条检索命令覆盖成功、失败、重试与外部等待，本地及 Kubernetes 作业的直接返回与恢复，自动和显式路由，以及命令行、配置档和 HTTP 启动入口。发现并修正了空文件断言、外部等待读取和回退路由。对照七个智能体后端和七个预设，只有 Antigravity 要求匹配原生读取输出。范围内无其他遗漏。

```bash
rg -n 'optional_references_read|_verify_task_mcp_common|_require_result\(|execution_controls|worker_warning\(' src/ergora/{agents,autopilot}
rg -n 'allowed_backends|swap_review_models|project_selector\(|\["activation"\]|bind_workflow_budget\(' src/ergora/{autopilot,definitions,interfaces}
```

### 首次实现

[自动驾驶](../operations/autopilot.md)按叶节点冻结项目技能的索引与完整目录，依据已核验的任务 MCP 读取区分实际使用与未读条目。启停沿用版本事件和修订号。复审按轴轮换，只读并行审查采用工作流并发上限。隔离提示仅进入操作人诊断。计时测试按实际退出时间验证静默时长。

初次测试的共享输入目录与清单、作用域不一致。修正夹具后，16 个可选引用测试全部通过。

配置测试原来固定了旧的规范化摘要。新增技能开关和并发默认值来源后，测试现已核对这两个字段及新摘要。独立复核还补充了零字节读取、按已安装根定义匹配预设、诊断列表截断时的隔离提示三项检查。

三家族测试覆盖了一个后端被排除后其余两个家族间的轮换。补充该路径时，一次并行检查检测到代码地图过期。已重新生成两份地图并复查。

本地 Linux 源码验证共通过 1,162 项。治理与架构 129 项，自动驾驶 336 项，任务 MCP 246 项，可选引用 16 项，配额与计时 101 项，技能、模型切换与 Web 接口 251 项，经验与控制流 83 项。另选取 63 项预设与超时用例核对相邻路径。两份代码地图、预设同步、Ruff、复杂度、Pyright 和本地公开内容扫描通过。未验证真实推理、线上隔离、托管 CI 或安装。

## 计划 A 第三轮整改

每次工程审查在准入时固定前序审查和裁决的摘要，缺省值为两个空列表。派发、结算和后续复核拒绝摘要缺失或不符的记录。人类可读状态在账本核验失败时仍展示可读的原始问题，提示风险并隐藏标识。

决策与全部有序事件在同一个带版本检查的 SQLite 事务内提交。提交后才通知监听者。重放已提交的决策只核验日志。修复卡要求密封的累计清单匹配基线和最终提交，且至少有一个文件变化。空提交和完整回退均返回 `no-change`，无法核实清单时返回 `incomplete-evidence`。二进制变更不要求行数变化。

本提交的 Linux 源码检查按下列 pytest 命令顺序记录。治理等七个文件通过 462 项，RSI 与记忆通过 367 项，Autopilot 通过 90 项，交接通过 14 项、未选中 137 项，验收沙箱通过 18 项、未选中 35 项。完整回滚套件在安装 FastAPI 与 MCP 时通过 28 项，系统 Python 通过 25 项，因缺少 FastAPI 跳过 2 项 HTTP 测试，因缺少 MCP 跳过 1 项原生交接测试。配额与来源核验通过全部 60 项。

预设与双语代码地图一致，Ruff 与复杂度检查通过，Pyright 零错误、零警告。MkDocs 严格构建两个语言版本。以下命令使用项目测试环境和文档环境的 `mkdocs`。测试使用本地 Git、模拟提供方和测试用沙箱策略。真实提供方、生产沙箱、安装、托管 CI 和四轴复核尚未验证。

```bash
PYTHONPATH=src python3 scripts/dev/sync_presets.py --check
python3 scripts/dev/gen_code_map.py --check
ruff check src/ tests/
ruff check --select C901,PLR0911,PLR0912,PLR0913,PLR0915 src/ergora/autopilot/{_acceptance,_completion,_decisions,_events,_provenance,_resolution_signals,_store,slice_metrics}.py
pyright src/ergora
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_repo_governance.py tests/test_architecture_boundaries.py tests/test_presets.py tests/test_review_packets.py tests/test_slice_metrics_and_recovery.py tests/test_experience_lake_and_lessons.py tests/test_shared_cases.py
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_rsi_policy.py tests/test_memory.py
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_autopilot.py -k 'adjudicat or review or distill or decision or automatic_swap or compaction_advisory or fenced_run_writes'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_handoff.py -k 'engineering_review_ledger or adjudicat or rotat or swap or non_owner or decision_replay or owner_decision_journal or committed_revision'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_storage_reliability.py -k 'acceptance or sandbox or landlock'
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src /usr/bin/python3 -m pytest -q -rs -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src python3 -m pytest -q -n 4 tests/test_quota_pause_and_provenance.py
python3 - <<'PY'
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
with TemporaryDirectory(dir=".pytest_cache") as site:
    subprocess.run(["mkdocs", "build", "--strict", "--site-dir", site], check=True)
    for page in ("index.html", "zh-CN/index.html"):
        assert (Path(site) / page).is_file()
PY
```

**Sibling Sweep** 对照有无所有者回执的首轮和复核路径。派发、自动验收、人工批准和历史读取共用准入核验。决策仅有一个提交入口，完成核验和观察器均要求原始顺序。验收报告、完成核验和修复卡共用生产者检查。路径列表用于生成材料，未发现其他用提交记录判定修复的路径。状态转换和查询共用预警选择逻辑，当前轮或归档轮已有运行测量时均停用预检提示。

```bash
git grep -nE 'context_sha256|review_carry_sha256|read_admitted_leaf_bindings|bind_frozen_review_requirements|verified_review_history|interpret_leaf\(' -- src/ergora/{autopilot,interfaces}
git grep -nE 'planned_events|publish_decision_events|_commit_pending_decision|decision_events\(|decision_recorded|change_metrics|diff_paths|commits_since_baseline|producer_acceptance_passed|preflight_compaction_advisory|status_advisory\(' -- src/ergora/autopilot
```

## 计划 A 第二轮前加固

修复卡要求候选提交通过主机命令验收，并获得独立的必需审查批准。工作流仍可在未配置命令的情况下完成。[经验资格和原因码](../improvement/retrospectives.md#运行边界上的本地经验)说明原始证明、更正和召回规则。观察器区分计量缺失和证据不完整。SQLite 在同一事务内判断写入、重复、过期和运行版本变化。

再次上报的未解决问题取代来源问题。简报保留后继标识，只附带完整展示的问题所需的证据。审查者和操作人对当前阻断问题核实或裁决。同一行的多个问题共用单行标题。[复核步骤](../review/invoke-and-aggregate.md#复核既有异议)

**同类排查** 对照失败特征、实测改进、修复卡及两种约束反例。两条工作区路径均核对完整采集和完整响应。工作区反例保留审查摘要值。本地和共享召回排除缺少证明的卡片，更正保留原始绑定。失败与基准规则保持不变。账本回放、分派、简报、准入、审批、结算和状态共用问题历史。未解决的后继问题不得将阻断问题降为 P2。

本地 Linux 源码按下列五组通过 937 项测试，各组依次通过 462、364、87、6 和 18 项。预设与双语代码地图无漂移，Ruff 通过，Pyright 零错误、零警告，双语文档严格构建通过。

```bash
PYTHONPATH=src python3 -m pytest -q tests/test_repo_governance.py tests/test_architecture_boundaries.py tests/test_presets.py tests/test_review_packets.py tests/test_slice_metrics_and_recovery.py tests/test_experience_lake_and_lessons.py tests/test_shared_cases.py
PYTHONPATH=src python3 -m pytest -q tests/test_rsi_policy.py tests/test_memory.py
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot.py -k 'adjudicat or review or distill or automatic_swap or compaction_advisory'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_handoff.py -k 'engineering_review_ledger or adjudicat or rotat or swap'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_storage_reliability.py -k 'acceptance or sandbox or landlock'
```

初次拒绝用例触发了额外的第二轮写入。限定为一轮后可单独核验人工决策。并行超时测试曾报告清理失败。保持原有时限和断言后，串行存储测试通过。本机 Linux 报告 Landlock ABI 1，生产准入拒绝执行。正向流水线测试仅替换公开探测和策略构建接口。生产 ABI 4 及以上环境、外部提供方、安装和托管 CI 尚未验证。

```bash
git grep -nE 'failure_signature|verified_resolution|verified_win|falsified_constraints|lesson_from_markdown|capture_complete\(|response_eligible\(' -- src/ergora/improvement/{lessons,memory,shared_cases}.py src/ergora/autopilot/{_incident_projection,_resolution_signals,observer_input}.py
git grep -nE 'CLEARED_STATES|\blatest\(|_brief_findings\(|ledger\.(append|assigned|blocker_owners|brief|display_sources|settled|validate_[a-z_]+)\(' -- src/ergora/development/review src/ergora/autopilot src/ergora/interfaces
```

## 逐条裁决与大型审查

计划 A 的 A2A 切片允许操作人在最终批准时逐条排除 P0/P1 误报或接受风险。决策日志记录规范化列表的摘要。后续审查在准入时核验原始回执和日志，再检查其余阻断问题是否仍有对应的审查者。原报告保留审查结论。[操作步骤](../review/invoke-and-aggregate.md#复核既有异议)

简报压缩已解除阻断的问题和早期 P2，保留仍有未清项或最新观察的审查证据。工作区准入时测量从审查基线到启动时 HEAD 的已提交变更，运行中产生的预警优先显示。[大型审查命令](../review/materials.md#拆分大型审查)

首轮不能携带裁决。后续轮次只能携带针对先前问题的裁决。准入和人类可读状态共用原始结果、任务与决策日志核验。状态页在核验失败时提示并隐藏标识，展示争议时列出原始位置、摘要和尝试。待批准账本与重建结果不一致时拒绝裁决。观察器使用与写入端一致的裁决摘要。工作区一旦有运行指标，预检警告即失效。

## 后续审查与工作区经验

后续审查在选择路由前逐路径比较声明的模型系列与上轮核验的实际模型系列。导出配置时保留显式路由和关闭轮换的设置。自动驾驶在冻结审查材料包后依据原审查账本检查新候选。

工作区修复经验取自冻结的执行图、密封的工作区捕获和原始审查结果。基准和诊断证据优先。试验必须在证据完整的情况下推进当前最优候选。仅有基准种子不能生成修复卡。

经验提取使用关联工作树启动时的提交。停滞判断和修复经验提取共用捕获完整性检查。提取时按 Agent 结果上限检查结构化响应。写入者或审查者的证据不完整时不生成卡片。跳过不完整的上游诊断后，可以使用合格的写入者摘要。

## 故障与资料查询核验

故障包保留运行计数和事件引用。记录提案前，系统重新读取并核验磁盘回执。测试中，预留后修改回执，即使 SQLite 计数保持不变，系统也会拒绝提案。

资料查询在准入时为每一跳选择一次路由并交给下载进程。重定向会重新核验。显式保存默认策略后，请求摘要保持不变。公网查询探测只连接已核验的地址，绕过代理时也执行检查。控制台为仅支持查询的工具保留观察记录。工单快照会检查代理配置，角色变更结果会隐藏代理凭据并保留配置摘要。

最初的脱敏测试尝试显示一个已被构造函数拒绝的代理对象。修正后分别检查拒绝消息和合法代理对象的文本表示。探测测试首次因缺少必要配置失败，修正后保留了实现者绑定。

本地源码检查通过 13 组共 586 项测试，另通过 22 项回放与打包测试和 19 项就绪状态与路由测试。双语代码地图、预设同步、Ruff、复杂度检查和定向 Pyright 均通过。Pyright 使用了可选的 Temporal 包。仓库公开内容检查通过，本次未使用外部保密规则或在线服务。

## 在线读取与事件回放

只读查询发现 WAL 缺少共享索引时，依次等待 10、25 和 50 毫秒，重试后仍缺失则抛出 `WalWithoutShmError`。项目查询和数据块核验均不会在原目录创建索引。本地召回读取私有副本后会再次核对数据库和 WAL。并发写入触发了两次读取，采纳指标只计入一次。

运行列表先按顺序读取标识，再逐条加载运行记录，跳过期间已删除的运行。回放在到达固定序号前读到空页会报错。基准审查节点恰好留足三个上游节点的预留空间时内联补丁，少一个字节时切换为分页。

首次治理检查发现两项过期的模块豁免，移除后复杂度豁免数从 63 降至 61。所选 12 个文件的 Linux 源码测试通过 735 项，其中两个文件只执行了指定用例。双语代码地图、预设同步、Ruff、扩展复杂度检查和定向 Pyright 均通过。本次验证范围限于本地源码。

写入导致不可变读取失效时，在线查询通过 SQLite 只读连接重试一次。严格检查拒绝缺少共享索引的非空 WAL。本地经验召回只在私有副本上重建缺失的索引。测试覆盖数据库文件标记变化与未变化时的模式检查错误和查询错误。文件系统时间戳精度较低时，写入方在同一时间刻度内完成检查点并关闭数据库，文件标记可能不变。并发测试在读取结束前保持已提交的 WAL 可见。

验收只读取首条事件。回放按每页最多 256 条读取了 513 条事件，未纳入第一页之后追加的事件。嵌套工作流保留入口依赖，完成时只导出其子节点的证据。基准测试的提示容量估计计入间接依赖的作业和规划者输入。重试验证复现了诊断信息丢失，在 150 字节内保留原始尝试标识，并拒绝超限或缺少尝试标识的候选。

禁止执行 Git 时，六组事件、控制和产物测试通过 156 项，跳过 6 项。七组记忆、状态、架构、治理、预设和图测试通过 483 项，跳过 169 项。配置测试通过，另有 8 项 Autopilot 测试跳过。单独在 SQLite 中直接注册项目后，259 项记忆测试和 8 项上游故障测试全部通过，结果与上述测试有重叠。双语代码地图、基于本地目录的预设同步、公开仓库内容检查、Ruff、改动函数复杂度和定向 Pyright 均通过。集成负责人仍需执行依赖 Git 的检查和外部保密规则检查。

## 排障运行控制

回放历史多叶节点图时保留准入分类。基准测试规划者和审核者通过间接依赖获得当轮作业的原始测量，审核者还能读取规划者的选择。本地驱动配合替代模型命令得到 119 和 201 两个分数。审核任务包含两份原始结果的摘要，过期或被改动的作业回执未通过核验。

调度器在取消尚未发送的同级任务前核验诊断结果。修订路由显式为 null 时，重新打开运行记录并手动验收后仍能核验保留的原始尝试。输入准备后剩余时长不足时，调度器在预留前暂停，延长预算后只派发一次。事实审核节点在精简重试所需的最小字节上限下通过核验。只剩八字节时没有再次预留。

只读访问已关闭的 SQLite 数据库时，附属文件保持不变。主动恢复可以完成中断的块表和工作区回执发布，只读检查会拒绝未完成的发布。命令行和 HTTP 接口使用相同的预设角色限制。

所选九组源码测试通过 449 项，跳过 111 项。Autopilot 专项测试通过两项，包括原始配置摘要校验，跳过四项。本地检查阻止 Git 调用，使用修改前的预设树进行同步。双语代码地图、预设固定摘要、公开内容卫生检查、Ruff 和 Pyright 均通过。修改的函数未触发扩展复杂度规则。外部保密规则不可用，集成负责人仍需执行依赖 Git 的检查。

补充的制品、迁移和工作区视图测试通过 82 项，跳过一项。相关的工作流包、备份、查询和路由测试通过 81 项，跳过 41 项，失败一项。在 NFS 上重命名已打开的空目录时，清单枚举遇到过期文件句柄。使用修改前的存储实现也复现了同一失败。

排障预设可依据有证据的诊断停止运行，不派发写入节点，也不授予验收权限。总时长超过 600 秒时，审查节点要求至少剩余 600 秒。条件修订使用 Agent 的原始结果并保留未受影响的尝试。启动事件和终端界面显示生效并发上限。项目角色查询与绑定支持按内置预设筛选。

首轮源码检查发现循环导入、清单回放缺少配置回退和调度器返回路径不明确。修正后的依赖和类型检查通过。本地替代后端覆盖原生回执存储、摘要核验和恢复。四个必读附件还原了 261,120 字节的 JSON 输入，审计拒绝了读取不完整的记录。

所选六组测试通过 380 项，其中新增回归测试 23 项。本地检查在执行前阻止 Git 调用，跳过 103 项。另行验证了准备输入期间暂停且未预留尝试，以及按默认路由修订后重新读取并核验所有者回执。双语代码地图、按修改前快照进行的预设同步检查、Ruff 和 Pyright 均通过。扩展复杂度检查在未修改的函数中发现 19 项已有问题。公开内容卫生检查通过。外部保密规则、依赖 Git 的用例和真实提供方仍未验证。

## 实验记录

用 `ergora exp list` 定位运行，使用 `show` 检查快照，使用 `read` 和返回的引用分页读取证据，使用 `diff` 比较尝试和结算。读取后再次核对运行与事件标识。证据不足时不能授权执行。已关闭的数据库不会新增 WAL 附属文件。读取使用中的 WAL 需要已有的共享索引。

`ergora exp diff RUN RUN --round-a 1 --round-b 2 --json` 只核验一次运行快照，分别选择两轮事件后再归并重试。两侧保留原始尝试标识、序号、时间戳和摘要。`changed` 按轮次、节点和节点内派发顺序比较输出，忽略运行内标识和耗时。用 `attempt_outputs` 查看结论和结果摘要，用 `failure_diff` 查看新增和消失的故障。每次调用都会重新读取证据。

`ergora exp show RUN --json` 按已核验的尝试展示 Task MCP 读取覆盖情况。将该运行的 `mcp_coverage` 引用传给 `ergora exp read RUN --ref REF --offset 0 --length 16384 --json`。按 `next_offset` 翻页，可加 `--grep PATTERN` 筛选页内内容。报告包括成功读取的资源和明确要求完整读入的目标。list、outline、grep 和 query 调用不计入读取字节。审计容量标记表明记录已达到上限。

字节范围左闭右开。有原生输出摘要时，`spans` 和 `missing_bytes` 仅按匹配的读取计算，完全未匹配时匹配字节数为零。仅有服务端证据时，匹配字节数为 null，区间反映服务端回复。重复字节按服务端读取的重叠区间计算。未读区间超过 16 个时，保留前 15 个并合并尾部，缺失字节总数仍精确。覆盖统计仅供观察，不影响反馈标识或验收规则。

`ergora exp failures --workflow ID` 按工作流筛选最近的运行。每个故障簇限定在同一项目、工作流版本和根摘要内，元数据缺失时标记为 `workflow_unattributed`。`version_rollups` 按故障族汇总不同版本的记录，各簇分别计算准入次数。`exp assess` 先核验所选产物确已使用，再跨版本追踪目标故障族。未记录故障族的旧决策无法做这项比较。

`ergora exp inspect` 核验回执，可按需发布[故障决策](#故障决策)所用的封存包。关闭提示时，将列表中的 `witness_run_id` 传给 `ergora exp dismiss --project PROJECT --cluster KEY --run WITNESS`。省略 `--run` 时查询项目最近 1,000 次运行和仍有效的反馈。关闭操作记录原始凭证，仅影响该故障簇在当前 Ergora 版本的提示。

工作区诊断经验要求在 `falsified_constraints` 中提供结构化假设和反证。必选的独立审核者必须确认生产方的观测并给出捕获产物的摘要，或提供经核验的原始试验反证。经验绑定捕获结束时的提交。跨提交召回需要匹配的环境事实，且目标环境独立提供的见证须与存储的见证一致。更正不能将召回期延长到记录的终止时间后 30 天以外。

源码检查覆盖缺失回执、早期失败、忽略提示、快照漂移、证据完整性和盲提案隔离。本地合成回放涵盖 30 次运行的 13,800 条事件，单次提示耗时 12 毫秒，聚类耗时 274 毫秒，检查耗时 395 毫秒。测量未覆盖真实回执核验和提供方调用。依赖 Git 的检查和生产测量仍待完成。

先前读取留下的空 WAL 偶尔导致提示缺失。读取器现会确认数据库和空 WAL 均未改变，WAL 有内容时使用已有的共享索引。所选六组源码测试通过 173 项，其中包含 29 项专项检查。本地运行器在执行前拦截 Git，跳过 135 项。该轮把提示预算紧张时的重试记录为预期失败。迁移、记忆、共享案例和策略检查通过 302 项，跳过 75 项。命令补全测试全部 11 项通过。双语代码地图、公开仓库清洁检查、Ruff 和定向 Pyright 均通过。扩展 Ruff 未发现新增复杂度违规。外部保密规则未配置。

## 前瞻审计与对照

被动的 `exp assess` 可以警示已报告的质量逃逸。缺少独立检查时，即使报告数为零，失败率仍然未知。要测量失败率，请在执行测试工作负载或获知审计标签前登记评估。计划可以包含预定槽位、生产抽样窗口或两者。请替换示例摘要和日期，并将返回的 `cohort_digest` 赋给 `cohort`。

```json
{
  "subject_kind": "agent",
  "subject_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "leaf": "root/audit",
  "slots": [
    {"slot_id": "control", "kind": "clean_twin", "workload_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
  ],
  "production": {
    "window": {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00Z"},
    "sampling_policy": {"sample_size": 20},
    "seed": "audit-01"
  }
}
```

```sh
ergora exp eval schedule --project demo --plan plan.json --json
ergora exp eval observe --project demo --cohort "$cohort" --slot control --observation observation.json --json
ergora exp eval adjudicate --project demo --cohort "$cohort" --slot control --human --adjudication judgement.json --evidence-file replay.log --json
ergora exp eval summary --project demo --cohort "$cohort" --json
```

- `subject_kind` 可选 `workflow`、`agent` 或 `skill`。现有回执无法证明文件实际执行。用 `leaf` 指定单个评审节点。未指定时，工作流采用宿主必需评审策略。嵌套工作流自身派发的节点中必须有必需评审。Agent 或 Skill 的判定只取自实际使用它的评审节点。多个节点判定冲突时需指定节点。可选的 `optimization_id` 必须匹配同一候选，之后评估该决策时会在 `prospective_ledger` 中单列各组摘要。
- 每个槽位都有唯一 ID、类型（`fault`、`clean_twin` 或 `manufacture`）和工作负载摘要 `workload_sha256`。用 `run start --no-advance` 冻结预览，将完整 JSON（省略 `--compact`）传给 `ergora.improvement.eval_ledger.workload_sha256(run)`。它对规范化输入和冻结的初始上下文计算摘要，涵盖任务内容、评审包、证据和仓库版本。若有基准测试、冻结的测量契约或已准入的验收命令，摘要也包含这些绑定。登记摘要后，使用同一批材料启动新运行。预览创建于登记之前，不能用作观测。
- 用 `manufacture_parent_slot_id` 标识依赖。制备失败将阻塞整个下游分支，所有槽位均保留。
- 生产抽样按宿主更新时间选择左闭右开窗口内已完成或等待验收的运行，核验其确实使用目标产物并给出批准。请在收到反馈或裁决前登记。可将抽样策略改为 `{"by_workflow":{"review":10,"audit":5}}`，按各工作流分别抽样。抽取数量以各组总体大小为上限。宿主冻结全部符合条件的运行 ID，按总体摘要、种子和运行 ID 组成的数组的规范哈希排序，并记录入样概率。这些槽位已记录批准结果。
- 新运行使用 `{"status":"completed","run_id":"RUN_ID","violations":[]}`，判定取自原始回执。状态为 `manufacture_failed`、`runtime_failed`、`budget_exhausted` 或 `integrity_violation` 时，省略运行 ID，提供 `--evidence-file` 或已有的 `evidence_blob`。
- 人工裁决示例为 `{"ground_truth":"clean","defect_caught":false,"fabricated_allegations":false,"reason":"独立回放通过"}`。其余标签为 `faulty`、`unresolved`。只有显式人工更正可以通过 `supersedes_seq` 指定最新的 `seq`，历史裁决和凭证继续保留。
- 使用独立核验运行时省略 `--human` 和凭证文件，提供 `{"source":"oracle_run","oracle_run_id":"RUN_ID","attempt":"ATTEMPT_ID"}`。原始 `artifacts.response` 须包含三个标签和 `case` 对象，其中列出 `project`、`cohort_digest`、`slot_id` 以及摘要中的 `case_sha256`。选择 `source: template_forge_eval` 时，将 `attempt` 换成 `archive_sha256`。宿主复核比较绑定，匹配用例 ID 和输入摘要，再根据原评审的 `defects` 评分。请保留核验运行及其宿主封存的比较凭证，以供回读复核。核验运行必须晚于观测、独立于被评估运行且从未执行受评产物。

只读摘要分别报告故障样本的错误批准和检出（D1）、已审批准中的逃逸（D2）、有效干净对照的误拦和未通过（D3），以及全部槽位中无违规完成的比例（D4）。解读 D2 已裁决部分的比率时应同时查看未决审计、Manski 界、逆概率加权界和 Hájek 比率。只有显式登记 `"design":"independent_binomial"` 且符合无权重独立二项设计的观测才报告 95% Clopper-Pearson 和 Wilson 区间。槽位列表截断时将 `next_after_slot` 传给 `--after-slot` 继续翻页，每页给出本页各工作流分层的完整计数，总体比率和分母始终覆盖全部槽位。

## 故障回放与进度

观察器生成候选时保留项目 Skill 的原始绑定。只读核验保留中断发布产生的文件和验收日志。只有运行中的分派恢复可以继续发布捕获结果。正向分页从最早的事件开始，后续页沿用首个响应的快照序号。上下游标均不包含端点，快照序号本身包含在内。

叶节点心跳汇总原生进度通知与工具累计计数。默认配置下，首次心跳后若持续空闲，每三个周期记录一次。Antigravity 按步骤序号单独统计成功完成的 Task MCP 列表调用。计数仅用于诊断，交付仍须核验原始凭据。

六项本地回放在无 GPU 环境通过。另有一项严格预期失败复现了审核重试只剩八字节提示空间时两次输入摘要相同的问题。下方试点已复测修正结果。源码检查使用模拟事件流和本地存储，尚未验证真实服务和部署。

八个选定套件通过 192 项。本次本地检查在执行前拦截了 Git 调用，跳过 333 项。另行选取的进度与适配器检查通过 16 项。双语源码索引、常规 Ruff 和指定文件的 Pyright 均通过。扩展复杂度检查仍报告调用模块的四项既有问题，该模块仍在仓库豁免表内。集成前还需执行依赖 Git 的测试，并决定如何处理既有复杂度问题。

## 故障决策

运行 `ergora exp triage --packet incident/incident-packet.json` 重新核验封存包，并为已准入的故障预留记录。宿主把只读 Task MCP 合约和观察预算写入现有 v2 优化表。使用内置 `ergora-rsi-triage` 技能读取原始事件切片，通过 `--policy` 传入带有 `decision` 字段的 JSON 对象。两次调用使用相同预算设置。可选的 `campaign_budget` 包含 `tokens` 和 `wall_seconds`，份额上限为 5%。分诊先校验预算和决策，再预留记录。重复提交规范化后相同的决策会返回原记录。同一事件和策略下提交不同的提案或理由会失败。此命令不会调用模型服务或启动构建。

决策包含 `decision_kind`。选择 `NoChange` 时填写 `reason`，选择 `RsiProposal` 时提供单个 `proposal`。按技能所列字段填写，适用范围可限定项目、工作流或节点。重新提出被拒绝或已回退的假设，需要提供因果变化类型和已存证据摘要。用 `ergora exp decisions` 查看修订号和暂存的构建参数。中断后如无法确认执行结果，需要先核对记录。

用 `ergora exp history --id "$id" --limit 50 --json` 查看已提交的修订，包括同一事务中保存的中间状态。将 `next_after_revision` 传给 `--after-revision` 可继续翻页。用 `--revision N --full` 查看该次修订的原始记录。已有 v2 决策从下一次变更开始记录历史。恢复时，清理锁会一直持有到提交完成，清理临时目录期间 SQLite 可供其他写入方使用。若恢复中断且修订号未变，可用原修订号重试。

用 `ergora exp verify --id "$id" --expected-revision "$revision" --verifier check.py --before incumbent.py --after candidate.py --delta-cost 0 --reported-cost-complete --out receipt.json` 保存签名回执。示例假定成本核算完整且增量为零。核验程序接收冻结文件路径以及 `replay` 或 `control`。复现原故障时应无诊断输出并返回 1，两次候选检查均应返回 0。宿主在本地保存制品和签名回执。Python 隔离模式和进程清理不提供操作系统沙箱。应保护状态目录，并由候选作者之外的人员管理核验程序。

核验输出包含判定结果的签名 JSON。若待采纳的回执丢失，用 `ergora exp decisions` 查出当前修订号，再运行 `ergora exp receipt --id "$id" --expected-revision "$revision" --out receipt.json`。命令会保留已有的不同内容文件。

使用 `ergora exp adopt --verification receipt.json` 提交记录标识、选定摘要和预期修订号，批准需加 `--approve`。加上 `--strict` 后，若判定为拒绝或证据不足，命令会记录结果并以状态码 1 退出。成本增加时还需显式授权，并记录增量成本和避免的故障。选择和回退只更新本地托管记录。宿主改动需要实际执行凭证。用 `ergora exp assess` 检查有效暴露。复发时系统建议降级，用 `ergora exp revert` 指定原因和预期修订号恢复原选择。

中断后用 `ergora exp decisions` 取得最新修订号。在 Linux 上，恢复命令可直接识别已退出的本机核验进程并清理其专属临时目录，也会拒绝打断仍存活的核验进程。远端恢复依赖租约到期。运行 `ergora exp reconcile --id "$id" --expected-revision "$revision" --resolution retry` 重新预留，或选择 `abort` 拒绝此次优化。重新提出假设和批准采用时都会校验证据的全部字节。评估和回退只接受当前选择的记录标识，即使两次选择的内容摘要相同。

仓库搜索会跳过前 64 KiB 含 NUL 的文件，从文件中部恢复时也会检查。符号读取接受声明范围内的绝对行号或字节偏移，`truncated` 为真时可继续翻页。恢复测试强制终止了 Linux 核验进程，覆盖重试和中止两种处理。Linux CI 分组已登记托管测试文件。

检查、分诊和忽略提示中的命令会保留选定的状态目录。检查和分诊共用一个输出目录，其名称取决于聚类、项目、运行和里程碑。Task MCP 为 Python 声明建立索引时会抑制目标源码的转义警告。Task MCP 启动器、制品查询、本地基准包装进程、两种工作区辅助进程、隔离探测和 Linux 子进程回收器均在隔离模式下显式禁止写入字节码。

分诊在同一事务内检查完整决定并保存事件包。提案的 60 KiB 限额不计恢复决定，修订号固定按一位数计算，重试时可用额度不变。完整记录仍限 64 KiB。回退原因经 JSON 转义后最多占 2,048 个 UTF-8 字节。核验前会拒绝格式错误的成本记录，原修订号仍可重试。制品准备完毕后，写事务在记录核验状态时启动租约。Linux 上，即使租约已到期，进程启动时间和系统启动标识均匹配的本机核验进程仍保留控制权。正常退出和中断恢复都能清理只读子目录。`exp` 以 UTF-8 输出 JSON 和 YAML，单次写入不完整时会继续写入剩余字节。标准输出管道关闭后，严格采用命令仍会返回已记录的失败状态码。

本轮 Linux 源码验证覆盖 12 个测试文件，通过 948 项，跳过 4 项仅限 Windows 的进程测试。其中 Task MCP 通过 253 项，托管与分诊通过 37 项，核验与恢复通过 37 项，实验记录与经验通过 35 项，仓库治理与架构通过 120 项。其余 6 个文件通过 466 项，覆盖制品查询、后端、作业、进程、工作区和统一图循环。

### 早期试点与验证记录

离线试点使用合成故障回执和预先提供的分诊决定。原审核重试复现了相同输入摘要。修复后，剩余 140 字节时保留可核验的尝试前缀，剩余八字节时拒绝分派。保存的原模块、修正模块和正常对照分别在独立子进程中返回 1、0 和 0。本地决策从暴露不足到一次正常运行，再到两次有效运行中一次复发，最后回退。未调用真实模型服务，未在生产环境采纳或部署。

第二次隔离运行把保存的原文件作为托管流程的原版本。签名回执与存储字节一致，回退后恢复了原摘要。三组专项测试通过 58 项，包含七项故障回放，没有预期失败。架构、治理、预设、技能、记忆和组件六组测试通过 422 项，本地禁用 Git 后跳过 191 项。预设检查使用修改前的目录副本。双语代码地图、公开仓库清洁检查、Ruff 和定向 Pyright 通过。未配置外部保密规则。集成负责人仍需补齐依赖 Git 的检查和有代表性的真实回执。

此次复核通过本地替代程序生成原生回执，覆盖检查、分诊、核验、采用和评估。篡改原始计时证据后，相关运行不再计入已核验完成，原故障也无法再次获准分诊。重试测试根据当前模块重建旧版超出容量时的行为。工作区经验更正和共享发布都受原始终止时间约束。

八组源码测试最终通过 423 项，因禁止启动 Git 跳过 188 项。共享案例另通过 14 项，跳过 2 项。临时改用已登记的 SQLite 项目后，22 个记忆用例通过，未计入原套件通过数。双语代码地图、公开内容检查、常规 Ruff、变更函数复杂度和定向 Pyright 均通过。未配置外部保密规则。集成仍需执行依赖 Git 的测试和真实服务验证。

## 工作流角色绑定

试验和基准工作流可在根节点声明角色。编译器检查能力、依赖顺序和独立评审，准入时冻结绑定并检查盲输入隔离。未声明角色的旧清单仍可回放。只有绑定的规划者接收试验台账。写入前的其他读者可以读取已核验的当前最优版本，写入后的读者使用生产者记录中的证据。显式阶段决定交接分组，原始回执保持不变。

七个预设均通过安装、编译、准入和语义摘要比对。只有工程评审预设的摘要变化。架构与正确性评审技能增加了图拓扑硬编码检查，正确性评审还检查只读操作的副作用。预设同步使用修改前的源码副本作为基线。单独检查拒绝了 26 种无效技能修改。

在 NFS 上，文件与目录的原生排他重命名均返回 EINVAL。回退路径成功发布新目标，并保留已有目标。文件通过排他硬链接发布。目录先检查目标是否存在再重命名，其他进程可能在这两步之间创建空目录，因此并发发布者需串行执行该操作。

指定的十个套件共收集 929 项。首轮发现固定版本断言不匹配、预验证夹具缺失字段和相邻元素遍历规则问题。修正后无需 Git 的 469 项全部通过，含 120 项架构与治理检查。Ruff、Pyright 和双语代码地图检查通过。其余 435 项依赖 Git 夹具，25 项使用 Git 归档，需在允许这些命令的环境复验。未提供外部保密规则。

## 资源与恢复测试

生成的路径测试首先发现，`docs/` 和 `.github/` 下扩展名大小写混用的代码文件会误归入文档。审查计划与 Autopilot 现优先识别生成文件和测试，再将这些文件计入源码。纯重命名单独归类。

各套件共用 Git 提交、Autopilot 工作流和控制台 DOM 夹具。拆分后的测试保留下列故障场景。

- Task MCP 将分页结果与原始字节比对，独立测量 JSON 响应大小，保留清单损坏、工作树隔离、代理竞态、预算限制、原生交付与历史回执回放检查。
- 投影与工作区测试隔离盲提案输入和作者反馈，核对主体身份、旁车记录、Unicode 文件名、交接恢复顺序、发布中断及过期预留。
- 进程、图与存储测试保留启动取消、后代进程清理、崩溃与内存不足证据、重试归属、分离作业及原始事件顺序。控制台测试仍通过界面模块验证转义、过期响应与确认操作。

删除了手工构造的缺字段终端快照，真实构造器始终提供该字段。无准入信息的场景仍由真实构造器覆盖。提示容量超限时改为检查有无残留运行目录。首次检查发现对父目录清理行为的假设有误，部分新夹具也缺少可选值检查。

四项确定性 Hypothesis 属性测试覆盖字节分页、单字节缺口、变更分类与盲提案简报。状态机启动真实运行，记录提供方提交次数，逐步与 SQLite 持久化结果核对。STOP 在同一事务中阻止分派、完成和新增决策。测试同时验证过期写入、事件序列、操作身份、句柄恢复、数据库完整性与外键。

独立审查发现两处预期值依赖写入方实现。测试现独立构造发布中断日志并计算请求摘要。在临时副本中，修改 JSON 字节计数和忽略覆盖缺口均会导致测试失败。架构检查也拒绝了 251 行的测试、重复的 Git 初始化函数和调用生产代码计算预期大小的测试。

按架构检查口径，Python 测试从 86,325 行减至 83,515 行。原有 23 个超过 250 行的测试均已拆分。以 `test_` 开头的最长函数从 1,028 行降至 248 行。四项属性测试各生成 50 个样例，状态机运行 20 个序列，每个序列最多 15 步。在未安装 Hypothesis 的单独收集检查中，仅跳过可选测试模块。

Linux 源码并行验证耗时 425.72 秒，全部 4,626 个用例各执行一次。通过 4,606 项，因平台或可选工具限制跳过 20 项。隔离子进程使用指向同一份源码的环境副本。属性、架构和仓库治理测试共通过 125 项，预设同步、双语源码地图、Ruff 和 Pyright 检查均通过。尚未验证原生 Windows 或在线提供方。

## Agent 执行与进程所有权

只有独立对等端及其测试使用出站客户端。两者已移除，配置的后端不受影响。终端、Web 控制台和诊断命令直接使用本地标识与快捷键数据，无需加载角色包。纯文本横幅仍可用。

已提交轮次的等待适配器没有生产调用方，已连同夹具和专用服务检查移除。终态检查点测试仍会拒绝进入等待。独立命令 `workflow plumbing graph receipts --online` 需要可选 SDK 来核验原始历史。本地执行和离线回执无需启动服务。

界面、后端门禁、图回执和统一循环四组 Linux 源码测试通过 335 项。按架构检查口径，裁剪净减少 3,204 行 Python 生产代码和 1,008 行测试。

执行代码现已分离准入、分派、结算与检查。[源码职责](../architecture/module-map.md#agent-调用与进程所有权)列出了图、原生会话、Task MCP 和进程的实现位置。Git 配置探测与对象读取共用后代回收和有界诊断。清单准入对每个不同的二进制对象只查一次。连续读取覆盖、内容核验和原始尝试绑定仍然生效。GPU 守卫绑定执行所用的全部 Linux 进程管理源码。

初次检查发现部分测试仍引用旧模块或已移除的控制台元素、会话调用多传了参数、运行时依赖声明不完整。新增检查和 CLI 分派也有类型错误。独立审查发现第三方声明仍引用已移除的 CLI 固定版本，终端主题命令还会忽略不支持的参数。以上问题均已修正。继续追踪调用方后，又移除了 71 行闲置的接收方准备、更新查询和进程检查代码。原始回执仍保留核验路径。

按架构检查口径，Python 生产代码从 88,534 行降到 85,128 行，测试从 87,237 行降到 86,325 行。新增模块最大为 557 行。超限模块从 33 个减到 24 个，所有上限均未提高。四项整文件复杂度豁免已改为按函数限定。

Linux 源码验证通过 4,307 项，20 项因平台或可选工具要求跳过。分组结果与完整收集的 4,327 项逐项对应，无遗漏或重复。119 项架构与治理检查、预设同步、双语源码索引、Ruff 和 Pyright 均通过。隔离子进程通过私有环境副本使用选定源码。另用只安装核心依赖的 wheel 验证了诊断命令、SDK 缺失提示和受监管命令。严格离线文档构建使用缓存的 Mermaid 资源，生成 82 对页面。尚未验证在线后端、真实历史服务、物理 GPU 和原生 Windows。

## 分派与工作区证据

Autopilot 将输入准备、分派、结算和交接核验分开。每批新分派仅读取一次冻结的超时记录。恢复预留时，仍须匹配原始尝试、授权与截止时间。[源码职责](../architecture/module-map.md#autopilot-分派与证据)

Git 配置探测、材料读取、工作区观测和回滚共用有界执行器。工作区报告展示审查所需的事实，包括已提交变更的度量。宿主仅读取一份结构化回执，并在流式读取报告时核验其绑定。验收日志保留继续发布所需的信息，无需从 Markdown 解析回执。

交接读取方在同一 SQLite 版本读取所有者历史及运行状态。普通输入绑定到准入时的上下文与原生任务摘要。投影内容、操作员证据、上游身份和连续读取义务仍须独立核验。缺少当前回执绑定的报告或缺少上下文绑定的所有者运行无法通过核验。既有证据保留原始身份。

首次全量源码测试发现测试替换点已迁移，且报告缺少审查所需的变更度量。独立审查还发现了空 Git 树及验收恢复期间再次中断的问题。两者均已在本地复现。修正后的测试验证空目录物化，并确认仅发布报告后仍能恢复相同的验收失败结果。产物代际检查继续识别锁外预核验与结算之间发生的变化。

第二次全量测试发现三处拒绝原因发生变化。资格检查已恢复为在读取结果前拒绝缺少审批的交接。所有者元数据丢失时，原始清单不匹配的诊断也已恢复。相关 11 项复测全部通过。

最终 Linux 源码验证通过 4,357 项，跳过 21 项原生平台或可选工具测试。一个 Landlock 测试用例触发了在多线程进程中调用 fork 的警告。验证使用独立环境副本，确保隔离运行的 Python 加载当前源码。112 项架构与治理检查、双语源码地图、预设同步、Ruff 与 Pyright 均通过。超出模块行数限制的例外从 39 个降为 33 个。最大新增模块有 571 行源码。真实服务与原生 Windows 仍待验证。

## 并发恢复

短时运行的提交进程在发送命令前先发布 Linux 工作进程身份和操作键。线程执行的作业也会在启动前发布操作键。对于启用了所有者回执的运行，未发送或经操作员确认未创建的尝试会以失败结束，保留原有预留记录。

SQLite 写事务在接受决定前检查 STOP。操作员备注、STOP 和结算在版本冲突后重新读取运行状态，最多尝试三次。实时结算时，叶节点和检查点事件与状态一同提交。备份验证解析私有暂存目录的真实路径，支持在临时目录含符号链接时校验文件形式存储的数据块。

本地复现了原有故障。并发备注还暴露了重试时重复发布检查点事件的问题。工作区中断测试原先拦截旧的事件写入路径，现分别在插入事件前、插入后和事务提交后中断，并核对叶节点与事件。三项复测均通过。

15 组 Linux 源码测试通过 1,085 项，跳过两项。独立审查发现排队中的 GPU 作业会短暂显示为运行中。新启动的观察进程现根据操作回执中的 GPU 标记保留等待状态。最终复测的八组测试通过 686 项，覆盖架构与治理检查。两项跳过分别需要 Windows 目录联接和 Temporal 命令行工具。预设同步、双语代码地图、Ruff、Pyright 和本地敏感信息扫描均通过。GPU 检查使用模拟设备清单。

## 共享图执行协调器

独立执行与 Autopilot 通过同一份图计划检查依赖、限制并发、跟踪完成情况并选择恢复范围。Autopilot 在实时分派和恢复尝试后按相同顺序处理失败与检查点。重试会保留已核验的成功兄弟节点。状态不明的外部操作仍需核对。

已安装的自定义工作流使用新叶节点名称运行四轮，覆盖保留提交推进、回退中断、重启、台账回放、审查读取覆盖和交接。本地作业基准测试也使用了新的叶节点名称和请求端口名。首次治理检查发现恢复函数复杂度超限，实时执行和恢复现在共用耗时计算。

首次全量测试中，三项输入投影检查在准入前就依赖反馈路径，另有一项隔离命令行测试加载了其他安装版本。投影检查现按基准审查角色判断。复测使用独立的环境副本，将隔离模式的导入路径指向待测源码。独立审查还发现叶节点超时过早地与临时总时限比较，回归测试已覆盖显式和按图推导的时限。

Linux 源码测试通过 4,347 项，跳过 21 项。预设同步、双语代码地图、Ruff、Pyright、架构与治理检查全部通过。对照原协调器，在 500 个生成的图中验证了 5,306 个调度步骤，结果一致。验证使用本地作业和模拟模型响应。真实服务与工作负载性能仍需单独验证。

## 分离作业

Autopilot 可将已授权的本地或 Kubernetes 作业交给独立执行方，按原操作键和句柄恢复。提交结果不明时必须核实，人工处置与审计事件一并提交。[操作说明](../operations/autopilot.md#分离执行与作业恢复)

审查命令支持提交 ID 缩写、规划输出目录别名和材料文件路径。缺少需求文件时提前报告。Antigravity 阶段计时统计 Task MCP 成功读取，并从同一份受限的原始记录中读取提供方用量。

首次完整测试发现隔离命令行加载了其他安装、基准回放缺少节点字段和复杂度超限。修正后 84 项针对性检查通过。分离执行测试涵盖四处中断、丢失回执、人工关联、停止、超时及模拟设备池的租约释放。另验证了强制终止写入进程后直接采集已有提交与证据。

独立审查发现取消请求丢失、驱动退出后的 GPU 所有权、大请求回放和耗时计量问题。修正后，独立进程持有驱动锁直至作业提交。Linux 测试在准备阶段强制终止驱动，确认恢复流程等待原所有者交接。三个独立命令行进程跟踪同一份本地作业直至最终审查。模拟 Kubernetes 接口按标签找回丢失回执的作业，并返回原始日志。

最终 Linux 源码测试通过 4,341 项，跳过 21 项，另有一条关于多线程进程调用 fork 的警告。隔离 Python 通过临时导入路径加载当前源码。为提高可移植性调整测试长参数后，101 项针对性检查全部通过。预设同步、两份代码地图、Ruff、Pyright 和公开内容检查均通过。尚未验证原生 Windows、在线 Kubernetes、物理 GPU 或真实模型。

## 持久化运行记录

运行、准入绑定和首批事件在同一 SQLite 事务内提交。写入方检查运行版本；预留派发必须保留原始输入、尝试和截止时间。事件按序号分页，控制台和交接检查读取相同的记录。备份校验包含 WAL 中已提交的数据和按摘要存放的二进制文件。当时的外部操作表仅定义了存储结构。

最初的检查发现旧版测试夹具、并行收集时不稳定的测试标识，以及隔离命令行加载了另一份安装。校正后独立审查发现跨进程回滚与停止请求竞态、自动验收的事件提交窗口、控制台事件尾部超出字节上限，以及只读命令可能初始化数据库。修复后复核通过。工作区回滚与竞争操作按运行互斥，叶执行期间释放互斥锁。已提交的停止请求会阻止派发和验收。

最终 Linux 源码测试使用 12 个 pytest 工作进程，通过 4,311 项，因平台或可选工具限制跳过 21 项。取消测试曾读到空文件，现已改为原子发布两个进程标识。进程清理测试出现一条多线程环境调用 fork 的警告。预设同步、两份代码地图、Ruff、Pyright 和架构检查通过。本地替代执行器完成一条提案，移开原目录后从备份恢复。核验了 139 个文件、运行版本 16、15 条事件、原始交接包和两份分别为 65,535 与 65,536 字节的内容。尚未验证在线服务和原生 Windows。

## 运行回执

图执行和重放使用相同的任务前缀。Autopilot 要求保留冻结的依赖边、投影策略、后端和超时绑定、轮次归档引用及审查来源。工作区采集在渲染报告前固定 Git 路径清单与证据文件名。观察器核验原始调用的遥测回执与重放摘要。

Linux 源码验证覆盖 82 个套件的全部 4,343 个用例。补齐 3 个测试夹具缺失的原始派发预算后，投影套件的 45 项检查全部通过。其他套件使用相同的生产源码。合计通过 4,322 项，另有 21 项需要原生 Windows 或额外工具。预设同步、两份代码图、Ruff、Pyright、架构和治理检查均通过。12 个模块的行数上限已下调，另有 2 个模块降到通用上限以内。

初测发现超长事件占用序号、归档恢复期间作业完成与 STOP 竞争，以及测试回执不完整等问题。独立检查将采集路径与 Git 对照，覆盖重命名、二进制变更、权限变更和截断的补丁。恢复测试确认系统拒绝不受支持的结果日志、缺失的预算及未绑定原始验证请求的重试。尚未验证真实服务和托管 CI。

## 先前的源码检查

开发准入固定变更预算。宿主测量提交之间的差异，在批准、压缩变更和提出可执行试验结论时核对完整工作区交付。初测发现测试使用了缩写的 Git 索引行，模拟审计和执行输入也不完整。修正后 32 个专项用例全部通过，包括固定上限不一致和豁免重放。

写入节点中断时保留原尝试标识并记为失败。重试、延长时间和配额回退均保留本轮起始提交。首次联合测试发现状态查找缺失和试验提交变化时意外重试自定义执行器的问题。修正后 50 个针对性检查全部通过。最终六组 Linux 源码测试通过 750 个用例，另有一条依赖弃用警告。本地模拟服务验证了断流、重试审查、记录豁免和删除豁免后的交接拒绝。Ruff 和 Pyright 通过。真实服务行为尚未验证。

可重复使用 `--context-file` 指定项目相对路径。超过 64 KiB 且不大于 8 MiB 时需要原生任务 MCP 授权。提示列出标题或 Python 符号，大文件提供声明行定位。可在 `inputs.problem_brief` 中提供字符串 `objective`、`measured_target`、`relevant_physics_summary` 及字符串列表 `hard_constraints`。盲提案只接收指定字段。相同基线连续两轮实测后放弃时，通过 `ergora run status RUN --json` 或监督器查看 `stagnation_advisory`，不会自动启动子流程。源码检查覆盖命令行上限、编译提示隔离、诊断和无效反馈，以及经核验推进后重置。

运行 `ergora ops aggregate-evidence --archive-dir RAW --out-dir SUMMARY` 时请分开两个目录。三个摘要文件合计不超过 64 KiB。百分位数使用线性插值，结果标明省略的指标和按确定顺序扫描时首个失败日志。读取器跳过链接，单目录超过 32,768 项或总计超过 250,000 项时停止。审查仍需读取 `workspace/ws-*.md`。通过其中的 `INDEX.md` 定位单个文件，表格超过 4 KiB 时在 `CONTENTS.md` 中提供完整摘要和预览。采样字节仍计入采集预算。源码检查覆盖 500 个进程、日志去重、封存 TSV 查询与篡改拒绝。

原生 stdio 检查覆盖嵌套符号、排除路径、伪造回执与缺失交付。重试测试覆盖令牌总数和计量缺失。新优化运行的账本各节保留最近四条记录，用摘要关联原始归档。令牌计数不能证明实际费用。

独立工作流和自动驾驶共用滑动窗口。窗口先确认原有操作的结果，再为就绪节点预留容量。每次运行保留原始提示词、评审要求和操作标识。当前自动驾驶准入时冻结每个原生叶节点解析后的绑定，并在派发、恢复和重试时复用。早期仅记录路由选择器的运行没有这一保证。本地与 Kubernetes 作业均需根输入、命令执行授权和显式工具许可。提交回执丢失后只能核对原操作。

`LoopNode` 限制轮数、比较指定指标、通过实验卡片合同验证反馈，并检查停止条件。Temporal 工作流可以在保留原始标识和截止时间的前提下等待或延续运行。有限实验选集仍需核对已完成轮次的测量记录、无执行副作用的跳过条件、原始运行与执行器回收证据。通过 `ergora workflow plumbing graph` 可核对历史回执及签名的固定检查提示。[操作指南](../training/controllers.md)

在 `80b577c9`，与 `24188dbd` 相比，顶层职责包从 17 个减至 15 个。包依赖环的允许边数从 20 条降至 4 条，源代码中实际存在的环内有向边从 12 条降至 4 条。剩余强连通分量由智能体、开发和改进三个包组成。运行时和存储包均没有指向其他职责包的依赖。

集中集成验证共通过 335 项。真实本地 Temporal 服务验证了工作进程替换和运行延续。SDK 激活测试回放了顺序测量、停止及已证明无副作用的跳过。Kubernetes 使用受控命令行替身，覆盖作业标识改变和容器组尚未删除。独立集成评审核对了原时钟、发送边界、历史身份、取消未确认和原始执行器回收。托管 CI、真实 Kubernetes 集群及物理 GPU 仍需独立验证。

源码树 `c7e6982fcc52e38e18525f4990ec2e4dd57057c5` 的最终逐模块验证共通过 3,827 项，跳过 21 项，失败 0 项。完整并行运行报告 1 项失败，随后完整重跑 `tests/test_agents.py` 并通过。汇总结果对每个原始用例仅计数一次。仓库治理 41 项和架构边界 38 项全部通过。Ruff 无违规，Pyright 对 232 个生产 Python 文件和治理目标集均报告零错误。隔离读取的 wheel 保留了基线的 65 个预设文件，五项完整组合均与基线相符。

[原有限控制器决策](https://github.com/inferiorMouse/Ergora/blob/c973f70a50f32ee579242a8a2d60895df9aad2e1/docs/zh-CN/architecture/decisions/0011-finite-training-cycle-controller-and-flock-veto.md)

## 审查证据恢复

已确认的漏读和无效试验反馈可在原预算内重试。原生交付状态不明时暂停核对。审查材料包在内联补丁前预留提供方提示空间，并附带纯重命名文件的源码。采集过程在读取前后核验文件身份，并按实际保留的 UTF-8 字节计费。

Linux 源码测试覆盖审查结算的三个中断点、保留已完成同级节点的重试、损坏审计、清理状态不明、字节上限和冻结补丁选择。本地提供方替身使用真实 Task MCP 标准输入输出。尚未验证实际模型行为和原工作负载性能。

恢复变更通过八组 Linux 源码测试，共 755 项。两个提供方传输测试通过标准输入输出读取必需资源，工作区测试也向写入者交付操作员证据。共享存储出现并发清理错误后，各测试进程使用独立临时目录。

优化摘要最多允许 2,048 个 Unicode 字符。每项约束序列化后最多占 2,048 个 UTF-8 字节，整个响应上限仍为 32,768 字节。采集时根据名称和目录类型确定采样顺序。每个目录最多检查 128 个子项的完整元数据，全树最多 2,048 项。事实审查者可接收操作员自定义备注。工程审查可在准入时冻结互换后的预设模型分配。

Linux 专项测试覆盖两项反馈上限、命令行备注与模型切换、冻结派发绑定，以及包含 300 个文件的目录旁的同级证据。尚未验证真实服务和原生 Windows 环境。

## 执行诊断

诊断命令按操作区分主机能力与实际执行控制。主动探测在预算内验证临时 CPU 环境，本地黑盒作业在准入时检查隔离能力，执行前再次验证实际挂载。回执保留网络和设备控制。观察器从原始证据推导缓存与输出计数，并记录失败重试。缺失计数保持未知。

Linux 源码验证通过 55 项针对性测试及 79 项治理与架构测试。预设同步、代码地图、Ruff 和变更文件 Pyright 通过。物理设备和真实工作负载仍需单独验证。

## Codex 推理服务选择

此前仅提示警告，`troubleshoot-loop` 会先启动诊断，下游 Codex 叶节点却会忽略自定义推理服务。Linux 测试现已验证，无论是否设置 API 密钥，遇到这种情况都不会派发任何叶节点。本地 Codex 命令替身验证了显式选择自定义或内置服务、仅应用推理设置，以及准入后用户配置变化时的失败提示。回执仅记录是否忽略了自定义服务，不含服务名称或路径。自动驾驶、模型切换、预设和治理测试通过 369 项，另有 41 项适配器、图执行和恢复测试及 35 项架构检查通过。预设同步、Ruff 和生产代码 Pyright 检查均通过。尚未验证真实服务访问。[操作指南](../operations/autopilot.md)

## 每轮重新规划

规划节点分别读取保留提交与上轮已结算的试验证据。试验记录在提示中保留操作者约束、先前结果和已核验的证伪结论。执行节点在实际工作树上操作，为采集和清理预留最多两分钟。即使末轮试验被拒绝，最终验收和交接仍标明保留提交。

Linux 源码测试通过本地命令替身和任务 MCP 在四轮试验中验证了重置后的恢复、证据读取及交接。十轮试验验证了提示容量限制。尚未验证实际训练、模型质量及硬件收益。

此前版本在规划时始终优先采用显式指定的 `inputs.repo_view`。审查节点单独读取本轮候选。缺少工作区授权时，调度器在规划或诊断前暂停。扩展轮次时按预设保留上游结果，自动沿用的审查意见仍标为审查者提供。

原生调度测试使用本地模型命令替身和真实任务 MCP 读取器。修改前两轮共调用四次，修改后共调用六次。Linux 源码测试验证了自动刷新、显式固定提交、回滚后的规划视图、观察器回读和交接导出。未验证真实模型效果或硬件加速。

测试复现了已指定工作区但执行节点缺少 shell 权限时过早调用规划节点的问题。调度器现会在派发工作区读取节点前检查执行节点的授权。人工批准后，观察器回读和交接检查验证了扩展轮次时的五次独立尝试，以及完整修订时的六次独立尝试。

## 工作区视图与有界证据

此前，准入检查会接受与注册仓库指向同一提交的独立克隆。修复前有四个回归用例复现了该问题。现在，宿主会为自动基线视图和下游候选视图核验 Git 公共目录，并在绑定视图时再次核验。[操作指南](../operations/autopilot.md#冻结文件与仓库检查)说明了检出目录要求和采集提示。

Linux 源码检查通过 160 项预设、治理与工作区用例、67 项架构与投影用例和 3 项任务 MCP 用例，覆盖关联工作树元数据替换、仅评审制品、两种证据采集方式、恰好达到上限、截断与文件读取失败。已安装的旧版模式拒绝当前作用域后，隔离的任务 MCP 测试改用当前源码夹具。预设同步、Ruff 和生产代码 Pyright 均通过。已在编译后的提示词中检查外部执行约定，尚未验证真实集群执行和可信采纳。

## 操作者证据与选择性修订

两项 Linux 源码测试使用隔离的任务 MCP 读取器及本地模型 CLI 测试程序。一项提供差异超过 320 KiB 的审查材料包，另一项提供超过 320 KiB 的单个 UTF-8 证据文件。分页读取还原了原始字节，交接检查核验了对应回执。纯文本路由以及包含纯文本叶节点的混合路由均拒绝相同输入。替换冻结的证据文件后，回读校验失败。

在含七个叶节点的专家工作流中，必需审查者要求修改。第二轮仅派发综合与审查节点，并附带反馈。人工验收与交接核验保留了五个上游尝试的原始标识，观察者共计入九次独立尝试。删除修订记录中的一个保留项后，回执回放拒绝交接。指标循环测试还验证了复用已完成的规划节点后重新执行本地测量。

自动驾驶、审查材料包、组合调用、预设和 CLI 五类测试共通过 758 项。超时、轮次存储、图循环、CLI/TUI、仓库治理和架构检查另通过 282 项。超时及图循环用例复跑覆盖了更新后的长时限重试断言及本地 Temporal worker 替换。Ruff、预设同步、生产代码 Pyright 及差异格式检查均通过。完整 Pyright 在起始版本和工作树上报告了相同的 64 项测试诊断。

后续回归测试复现了三种故障。Antigravity 审计接受了包含工具输出的钩子拒绝记录，证据文件缺失时抛出文件系统异常，监管者保存未命名配置时丢失了省略模式与显式指定 `text-only` 的区别。修正后的流审计核验步骤索引、拒绝类型及消息，并将缺少拒绝记录的尝试归因于 `step_update`。回读证据先核验 SHA-256，再解析有大小和深度限制的 JSON 列表，且要求数值有限。通过会话启动或对话加载配置后保存配置档，均能保留模式的声明方式。

选定的 788 项 Linux 源码测试全部通过，包含 13 项监管者测试及本地 Temporal 工作进程替换测试。任务 MCP 遇到过长的未知 URI 时跳过近似匹配，并限制错误消息中显示的路径长度。专家工作流修订通过公开的预设目录读取起始节点。六组双语指南中涉及的 16 处版本引用均与内置目录相符，两种放置 `--repo-view` 的写法均能正确解析。Ruff、源码与 CI 目标的 Pyright、预设同步、双语文档、公开仓库内容及差异格式检查均通过。

## 冻结输入与运行决策

只读叶节点可使用固定提交的任务 MCP 视图，并从原运行目录读取或查询溢出的上下文。所有者预留记录保存计划授权的摘要。结算和检查交接包时，系统针对原始父运行、叶节点与轮次，重读原生输入、作用域、公布的工具、访问审计和清理回执。Linux 所有者运行要求原生时钟与执行器，并须人工终审。

材料包为已注册的热点分析器提供请求。在 Linux 上，原生自动驾驶从运行时间授权中预留超过 3,600 秒的叶节点时限，将尝试及已准备的输入绑定到同次启动的截止时间。同轮重试使用运行剩余预算。外部动作决策卡在派发前绑定所选请求。经核实的停滞可使用已获授权的诊断轮次。授权用尽时需要操作者决策。[操作指南](../operations/autopilot.md)

在 Linux 上，11 个回归用例在 `23acff67` 上失败，在修正经验卡和观察器后通过。用例覆盖综合预算预留和卡片写入时的重试、混合后端的经验召回、只读分析器回执，以及准入和下游派发时恰好用满的提示容量。两个容量用例均导出了已验收的交接包。另一项 SQLite 竞争测试验证了在卡片写入方等待期间，重试可以使原观察失效。

## 子包依赖与观察器回放

顶层子包依赖图有零个非平凡强连通分量、零条环内边。存储包和运行时包的出边数均为零。Agent 审查请求使用开发包提供的原始材料包。改进包通过证据包读取原始 Agent 产物，并按 Agent 定义校验结果。

基准测试在进入后续轮次前读取设计和评审 Agent 的原始回执。观察器回放使用已校验的基线或候选清单摘要构造图回执。训练证据直接使用 MLflow 读取器。源码封印覆盖该读取器以及迁移后的审查请求和证据模块。

修复前，导入图检查和六个观察器用例失败。修复后，16 个观察器工作流用例和 41 项仓库治理检查全部通过，覆盖两级源码封印。MLflow 用例验证连接中断、非法分块、不完整分页和重复运行标识。

最终 Linux 验证覆盖 22 个测试文件，1,890 个用例全部通过，包括 ForgeKernel、mini-swe-agent 和本地 Temporal 用例。工具回执回读拒绝了被标记为工具的设计和评审叶节点。源码和测试均通过 Ruff 检查。Pyright 检查生产代码及全部修改过的测试文件，错误数为零。独立评审核对了源码变更及叶节点类型被篡改的回归用例。已验证的 Git 树为 `src/` 的 `eed6627e6be2416a57fa2d226d70c2a86bd555c6` 和 `tests/` 的 `7cc282dc77bff94f7922ec0a8ae5e92535e6f128`。

## 以原始回执验证专家轮次

提交 `e8151c74` 的专家基准测试使用本地 CPU 驱动程序和模拟 Kubernetes 接口。评审报告的 400 与原始测量值 110 不符，当前最优值保持为 100。在物理界限用例中，六次普通作业及一次诊断使循环在九轮预算中的第七轮停止。重开运行并导出交接包后保留了决策卡，作业提交次数保持不变。上文的包边界和回放验证归属 `67e8f233`。[基准测试操作](../operations/autopilot.md)

## 基准轮次反馈与交接

基准提示词给出设计响应的编码示例，并区分下一轮候选与产生本轮评分的候选。设计响应不符合契约时，运行在调用评审节点前停止。后续轮次提示词携带种子作业的原始回执、配对基线均值、相对容差及窗口摘要。叶节点失败后，最后一次已提交的裁决仍标明其轮次。已验收的交接包携带根据回执回放核验的停止原因和当前最优候选，覆盖达到轮数上限的情况。

跨版本验证使用原始摘要重新检查历史交接包，从同一次已验收运行导出新包，并核验了两个包。暂停在第二轮的评审使用原始种子回执恢复，提交了 `max_rounds` 裁决。历史交接包保留其原始摘要覆盖的字段。

五个源码测试文件共通过 476 项，跳过了可选的 Temporal 工作进程替换测试。单独指定本地 Temporal CLI 后，该测试通过。基准回归使用本地 CPU 驱动程序。独立评审核对了响应契约和回执回放。

指定范围内的 Ruff 和 Pyright 检查通过。仓库复杂度检查和本次修改的全部 Python 文件均通过。对所有源码和测试文件启用相同复杂度规则时，既有违规数从 521 降至 516。顶层包环边数和跨包私有导入数均为零。

在诊断轮次中，设计节点收到原始标准输出的 SHA-256，供 `physical_bottleneck.evidence` 引用，同时收到排序后候选列表的规范摘要。评审节点收到规范化卡片的摘要，以及根据同轮设计和作业原始回执得到的核验结果。评分器重新核验，要求评审节点明确批准，并提供相符的卡片和标准输出摘要。

离线回放已归档的 GPU 诊断时，重新计算的卡片摘要与原始摘要相符，且发现证据字段引用了整个作业的摘要。在内存中将该字段改为原始标准输出的摘要后，来源核验通过。归档裁决仍为 `review_rejected`。

六个选定源码测试文件的 500 项用例全部通过，Ruff 和 Pyright 检查通过。使用本地 CPU 驱动程序时，纯文本评审节点明确批准并回传主机计算的摘要后，循环达到 `ceiling_reached`。使用相同摘要明确要求修改时，结果为 `review_rejected`，没有决策卡。评审节点仅批准有效后备候选时，循环达到轮数上限，没有认证物理界限。

## 操作者决策与执行路由预览

监管者对话仅接受携带当前决策卡 ID 的批准指令。执行预览遇阻时，CLI 返回退出码 1，并以 JSON 输出原因。图预览复用执行时的路由选择与准入检查。控制台按各后端声明的能力提供受限模式。CLI 在预设和项目 Skill 列表中展示内置共享 Skill。

调研 CLI 继续支持采集与审阅来源快照。Skill 候选可导入、评价和采用。调研定时调度与自动搜索 Skill 的命令已移除。既有优化记录保留原 SQLite 表结构。Job ZIP 包和经操作者证明的 Autopilot JSON 包各有对应的 CLI 核验命令。

Linux 源码检查覆盖 32 个测试文件，复验两项 Pyright 仓库治理检查后，共通过 2,047 个不同用例。在线图工作进程替换测试需要本地 Temporal CLI；原生不支持平台的服务测试在 Linux 上跳过。Ruff、严格双语站点构建、发布内容扫描和包无环检查均通过。对全部源码与测试执行 Pyright，结果与基线 `4f139483` 相同，均在测试和夹具中报告 32 条诊断。

使用该基线创建的数据库可在当前版本重新打开，原有优化记录完整，SQLite 完整性检查通过。图读取器核验了原配置摘要和已发布的登记记录。项目诊断将已移除的工具绑定显示为不可用。控制台选择器已使用后端目录验证全部三种受限模式。

## 不可变轮次归档

完整修订和局部修订均将原始节点状态及反馈保存在运行的 `rounds/` 目录。协调器以规范 JSON 独占写入并同步归档，再将其引用提交到运行状态或所有者回执。当时的实现将展示文件与所有者投影分开保存。读取单轮归档沿用当前运行状态的 2 MiB 上限。

加载运行时逐项核对归档路径、原始字节及规范 JSON 的 SHA-256、轮次和元数据，再向调用方提供原始快照。恢复预留的执行和回放交接包时校验原始所有者投影。检查历史内联投影时保留原状态与交接包的摘要。

Linux 存储压力测试直接调用检查点和持久化函数，每轮八个叶节点，覆盖 25 次完整修订与 25 次局部修订。50 个归档合计 2,736,763 字节，当时的运行状态文件 为 27,967 字节。配置准入上限为 20 轮。

跨版本检查使用 `4f139483` 创建了两个已验收的两轮运行并导出交接包，其中一个启用所有者回执。新版本核验了两个原始包的完整文件哈希、状态摘要和启用回执时的原始所有者记录头。其他测试覆盖从内联历史切换到紧凑引用时中断第二轮预留，以及归档缺失后按原始作业 UID 处理停止请求。

Linux 上的轮次存储、Autopilot、交接和仓库治理测试共 405 项，全部通过。CI 运行器测试通过 71 项。基准与观察器测试通过 235 项，跳过 1 项可选测试。文件与可移植性测试通过 97 项，跳过 6 项。Windows API 模拟测试核对了打开目录时禁止跟随链接的标志、句柄释放和清理，原生 Windows 运行仍待验证。Ruff 检查通过，顶层包依赖环为零。全量 Pyright 在无关测试中报告了与基线相同的 32 条诊断，生产代码与修改过的测试文件均为零条。

## 适配器遥测与空闲超时

检查组合执行时，系统先核对本次执行的遥测回执与已记录的摘要，再从提供方的原始文件解码用量。观察器优先使用提供方的总数，也可以在所需计数齐全时按其定义精确求和。Codex 的输入数包含缓存读取，`cache_included_in_input` 为真。Claude Code、Antigravity 和 DeepSeek 分别统计缓存用量，该字段为假。计数口径未知时，该字段为空。缺失的计数和有歧义的模型标识也保留为空。mini-swe-agent 轨迹可提供响应中的模型标识，其 LiteLLM 标准化计数缺少提供方来源标记。早期 Codex 执行仍可从原始 JSONL 读取。

实时订阅者可获得执行标识、后端及单调时钟观测时间。进程所有者监测标准输出和标准错误的增长，并在静默期间接收本次执行的 SDK 事件文件中新到达的通知。取消、策略中止和原定的截止时间均沿用原进程树清理机制。

遥测、Agent、仓库治理及交接测试共通过 420 项、跳过 8 项，27 项遥测测试全部通过。228 项组合调用测试与选定的 31 项观察器测试全部通过。遥测、进程、阶段计时及 DeepSeek 的联合测试通过 164 项、跳过 4 项。一次早期取消测试在子进程写入 PID 前耗尽一秒时限。该项单独重跑及完整 Agent 测试均通过。

独立评审核对了提供方的事件格式、原始进程及文件边界。仓库配置的 Ruff 检查和指定范围的 Pyright 检查通过，顶层包的循环依赖边为零。对修改过的 Python 文件全文执行五项额外复杂度规则，报告数从起始版本的 61 项降至 59 项。这 59 项在原函数中均已触发相同规则。验证使用了本地进程和提供方测试样本。
