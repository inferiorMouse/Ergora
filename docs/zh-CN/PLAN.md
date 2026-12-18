# 当前实现与交付计划

[English](../PLAN.md) · 简体中文 · [文档索引](../README.zh-CN.md)

[协作约定](../../AGENTS.md) · 历史结果仅适用于原始范围。

## 当前交付

[模板工坊和可选设计评议](delivery/bundled-presets.md#第-8b-步)现已冻结设计交接，并在独立审计前核验获胜归档。[证据报告](review/evidence-reports.md)在调用和回放时按原始授权核对引用。真实模型质量和采纳仍需独立证据。

[模板工坊与回放资格验证](delivery/bundled-presets.md#模板工坊与结构化回放资格验证)基于 `d510a59f` 通过 534 项源码测试和 143 项补充检查。Forge 和结构化 RSI 共用行为资格检查及宿主执行回执。历史晋升保留评估器和判定逻辑的原始摘要，新认证要求摘要与当前代码一致。

[第一阶段](delivery/foundation-hardening.md#第一阶段)按叶节点独立设置推理强度，推进试验版本须有独立测量。[自动驾驶指南](operations/autopilot.md#优化试验)说明核验程序和对账方式。执行节点默认仍使用 `high`。

[B 部分](delivery/foundation-hardening.md#b-部分) R2 新增挂载感知的 Landlock 授权扫描、确定性多进程 Python 压缩索引、静态分析准确度修复、64 路径测试质量回填及统一五态覆盖报告。R1 修复 Git 行数统计、符号链接预算和命令行短写问题。

[第 8B 步 R4](delivery/bundled-presets.md#第-8b-步)在交接时按冻结图核对节点依赖。每项必需宿主检查都须绑定工作区回执中的写入节点和尝试。局部重跑须重新执行要求宿主检查的审查。真实模型和迁移效果尚未评估。

[审查容错](delivery/graph-execution.md#审查容错)支持选择性重试和联合裁决。所有受合同约束的回复都须有效，只有审查者参与表决。回放时核验沿用的尝试和中断的重试。

[第六步目录重组](delivery/foundation-hardening.md#第六步目录重组)将审查代码移入 `review`，新增目录依赖无环检查。六组 Linux 源码测试通过 5,415 项，跳过 146 项。

[分类型故障托管](delivery/graph-execution.md#分类型故障托管)把回放绑定到文件和资源包。评估核对实际执行、跨尝试读取和各次写入凭证。真实服务回放仍待验证。

第 4C、5A 和 5B-1 步的合并检查分别通过 565、387 和 378 项。第 5A 步跳过 4 项 Windows 专用测试。[故障决策](delivery/graph-execution.md#故障决策)将提案与材料包一并提交，重试时保持原有额度，实验命令以 UTF-8 完整输出。

[项目技能与审查轮换](delivery/graph-execution.md#项目技能与审查轮换)现已覆盖等待和重试期间的输出摘要核验、停止后的认证读取、材料包快照隔离和单个超限技能的跳过。

[故障与资料查询核验](delivery/graph-execution.md#故障与资料查询核验)在记录提案前重新读取回执，公网资料连通性探测只连接已核验的地址。控制台按工具能力显示网址观察表单。

[计划 A 第十轮整改](delivery/graph-execution.md#审查轮次存储)已处理交换模型复核提出的七项问题。审查轮次元数据和每位审查人的结果分别归档，超限或无效响应可在验收时中止，轮次损坏时 STOP 仍取消原任务。[测试治理第一阶段](delivery/bundled-presets.md#测试治理第一阶段)记录当时的基线。[Linux 测试分组](delivery/site-and-wheel.md#linux-测试分组)现将 94 个模块分为 6 组。

[逐条裁决与大型审查](delivery/graph-execution.md#逐条裁决与大型审查)在复核前核对原始回执和审批日志。[后续审查与工作区经验](delivery/graph-execution.md#后续审查与工作区经验)保留默认模型轮换，排除不完整的修复证据。

## 历史交付与原始验证范围

[图执行与恢复](delivery/graph-execution.md)覆盖回放、凭证、决策、角色、预算、作业归属与交接。

[并发恢复](delivery/graph-execution.md#并发恢复)保留分离作业的进程归属、STOP 请求和已提交结果。

[图执行协调](delivery/graph-execution.md#共享图执行协调器)统一依赖和恢复规则。

[分离作业](delivery/graph-execution.md#分离作业)支持按操作键恢复并记录人工处置。

[运行记录](delivery/graph-execution.md#持久化运行记录)使用 SQLite WAL。

[运行回执](delivery/graph-execution.md#运行回执)固定提示布局和工作区路径。

[复核与恢复](delivery/bundled-presets.md#复核与恢复)要求自动验收前核验阻断问题已解决，并保留重试证据和用量。

[预设目录集成](delivery/bundled-presets.md#预设目录集成)通过 14 组共 1,248 项测试。

[七项预设](delivery/bundled-presets.md)将优化报告模板和流图分析改为按需挂载的技能。[迁移指南](delivery/retired-presets.md)

开发与排障闭环可按叶节点选择[合并请求精简技能](delivery/bundled-presets.md)。

审查分片、离线预检和工作区恢复已通过[源码集成检查](delivery/foundation-hardening.md#审查与工作区集成)。

中断后，自动驾驶可封存写入节点留存的证据，并在只读节点暂时断流时重试一次。[恢复检查](delivery/graph-execution.md)已在本地通过。

自动驾驶封存[提交变化和审查读取覆盖范围](delivery/graph-execution.md)，豁免硬性变更预算需要有记录的人工决定。

审查者可[审查固定提交](review/materials.md#审查单个提交)的依赖环与模块结构，并按需统计提交时间窗口内的变更。当名称绑定冲突、别名以 `__` 开头或本地 `typing` 遮蔽标准库时，审查会保留运行时依赖。文件名主干含点号时不会遮蔽导入。差异提示会披露跳过的测试符号链接和注释变更涉及的无效 Python 源码。参见[源码验证，457 项通过](delivery/foundation-hardening.md#离线审查计划)。

审查者可[拆分大型本地差异](review/materials.md#拆分大型审查)，并检查运行时循环、候选符号来源、测试质量、近似克隆和配置使用情况。混合语言差异会披露 Python 覆盖限制，调用者样例保留完整计数。参见[源码检查](delivery/foundation-hardening.md#离线审查计划)。

[测试提示](delivery/foundation-hardening.md#自动测试质量提示)省略过期的材料包提示。切换前的在审材料包必须重新准备。

当时的[架构检查](delivery/foundation-hardening.md#架构边界)覆盖跨包私有导入、核心调度与预设隔离、模块行数上限、过期标记及 SQLite 版本写入归属。

自动驾驶支持跨运行工程复审、补丁索引和三种冻结源码视图的按需读取。

工程审查支持冻结[离线预检证据](delivery/bundled-presets.md#工程审查)，并可建议附加安全技能。

工程审查要求每个 P0/P1 写明触发条件。响应不完整或批准结论矛盾时无法通过验收。

自动驾驶支持大 UTF-8 上下文文件，固定显式盲提案摘要，并报告连续实测未推进的轮次。是否继续分叉实验由操作者决定。

可用 `ergora ops aggregate-evidence` 汇总本地归档。审查节点可按证据索引独立读取已封存的工作区文件。

准入展示各后端的沙箱并拒绝不完整的提供方路由。观察器核验仓库读取交付，统一缓存令牌计数。

优化审查支持[更长的反馈和按目录采样的证据](delivery/graph-execution.md#审查证据恢复)。

自动驾驶在重试审查叶之前[核验主机拒绝原因](delivery/graph-execution.md#审查证据恢复)，并计入中断尝试的耗时。

[执行诊断](delivery/graph-execution.md#执行诊断)按操作区分主机支持与实际控制，并按原始尝试推导令牌计数。冻结仓库支持[声明大纲与符号读取](delivery/bundled-presets.md#只读准入)。

工程审查现在会冻结验证范围，在 `static-only` 下将上游 PR 说明中未附日志的外部测试/CI 描述记入 `limitations`，规范 `findings[].file` 路径，并将完全相同的问题只展示一次且列出所有来源。[审查证据与派发顺序](delivery/bundled-presets.md#工程审查)

自动驾驶可按摘要为叶节点冻结项目技能。起始配置默认使用训练优化闭环。[项目技能与优化预设](delivery/bundled-presets.md#项目技能与优化预设)

只读叶在准入时按后端选择任务 MCP。报告作者仅在明确要求时生成 HTML，排障工作流仅向诊断叶提供根因诊断技能。[模式选择与预设验证](delivery/bundled-presets.md#只读准入)

自动驾驶在派发任何叶节点前检查受限 Codex 路由。可通过 `--codex-config` 为本次运行选择推理服务。[服务选择](delivery/graph-execution.md#codex-推理服务选择)

训练优化闭环从已核验的保留提交重新规划，并保留已拒绝试验的证据。扩展轮次时，盲提案和前置诊断按预设保留。最终验收时选择 `revise` 会重新执行整个工作流。[规划与修订](delivery/graph-execution.md#每轮重新规划)

自动驾驶在授予工作区视图前核验仓库身份，并在采集记录开头提示证据缺失。优化预设现区分远程探索性测量和经核验的采纳决策。[工作区检查](delivery/graph-execution.md#工作区视图与有界证据)

自动驾驶现支持分页读取操作者证据，按需冻结审查材料包的 head，并在剩余运行预算内为失败叶节点重新分配超时窗口。专家工作流自动修订时保留已核验的上游尝试。回读证据时要求 JSON 列表与冻结的摘要相符。Antigravity 的流审计按步骤索引核验执行前的拒绝记录。[验证与回执回放](delivery/graph-execution.md#操作者证据与选择性修订)

自动驾驶现将冻结的仓库视图和超大上下文绑定到原生叶节点回执。有界运行会展示外部动作与预算决策，并可检索和提炼绑定原始证据的本地经验。选定的 Linux 测试通过 1,090 项，跳过一项需要 Temporal CLI 的用例。[运行集成](delivery/graph-execution.md#冻结输入与运行决策) · [源码检查](delivery/foundation-hardening.md#运行集成检查)

集成源码现已包含适配器遥测、绑定决策卡片的检查点编辑、作业取消原因及有界制品查询。选定的 Linux 测试通过 680 项，跳过五项原生 Windows 用例。[集成检查](delivery/foundation-hardening.md#集成源码检查)

Agent 执行记录保存提供方报告的模型、用量及其来源摘要。独立 SDK 通知可以延长静默叶节点的空闲等待时间，直到原定的截止时间。[交付记录](delivery/graph-execution.md#适配器遥测与空闲超时)

该版本的 Ruff 检查覆盖 Python 示例，并检查评估、复盘和 RSI 策略模块的复杂度。Autopilot 时序测试使用注入的时钟核对重试耗时，并在驱动器结算之前核实原生进程的取消结果。[源码交付记录](delivery/foundation-hardening.md#评估模块规范与-autopilot-时序)

监管者对话将批准操作绑定到显示的决策 ID。CLI 和 HTTP 预览报告所选叶节点的实际绑定。移除定时调研和自动 Skill 搜索后，仍可手动调研与评价 Skill。Linux 源码验证通过 2,047 个不同用例，跳过 2 个。[交付记录](delivery/graph-execution.md#操作者决策与执行路由预览)

早期超时实现会在准入时记录逐叶硬时限、空闲时限及其来源，并在并行审查和同轮重试中沿用原始授权。当时选定的 268 项测试全部通过。[交付记录](delivery/bundled-presets.md#逐叶超时授权)

Autopilot 将完整轮次和局部修订前的轮次快照存入按摘要寻址的不可变文件。归档 50 轮的存储测试中，当前状态文件为 27,967 字节。恢复运行和核验交接包时都会核对归档的原始字节。[交付记录](delivery/graph-execution.md#不可变轮次归档)

任务 MCP 可授予外部制品的分页读取和有界只读查询权限。选定的 191 项 Linux 源码测试及另行运行的 106 项架构和 CI 检查全部通过。[交付记录](delivery/foundation-hardening.md#外部制品查询)

本地制品句柄通过分块摘要表绑定外部文件。任务 MCP 的快照分页读取复用同一个校验器。选定的 Linux 源码测试通过 374 项，跳过八项可选集成测试。[交付记录](delivery/foundation-hardening.md#本地制品句柄)

维护者可在发布前检查并更新内置定义的版本与摘要引用。原生会话包和存储观测数据共用规范 JSON 编码器。[交付记录](delivery/bundled-presets.md#同步内置定义)

基准诊断提示词标明原始标准输出和冻结候选集的摘要。测量评审节点收到提议卡片的摘要，独立核查物理证据后决定是否批准。评审节点还收到用于跨轮比较的种子测量值与评分窗口。已验收的交接包提供核验后的停止原因和当前最优候选。[交付记录](delivery/graph-execution.md#基准轮次反馈与交接)

审查恢复在重试前核对原始执行记录。材料包准入向审查节点提供冻结的上下文，并标记声明其他提交的检查日志。选定的 832 项源码测试全部通过。[源码交付记录](delivery/bundled-presets.md#审查恢复与源码证据)

[站点、wheel 与可移植性验证](delivery/site-and-wheel.md)保留原验证范围。参见[作业基准测试](operations/autopilot.md)与[只读回放](improvement/retrospectives.md)。

[预设目录](delivery/bundled-presets.md)中的模板编写与审查节点共用根级技能。另见[执行路径](delivery/development-runtime-removal.md)、[作业运行器](delivery/job-runners.md)和[提示词度量](delivery/autopilot-prompts.md)。

## 必须保留的契约

历史开发记录保留原始运行的计划审批、候选、可信检查和独立审查。静态定义继续保留完整的祖先资源继承与逐层收紧的权限边界。原始任务、运行与意图标识、先记尝试后发送（attempt-before-send）、未知状态对账（unknown reconciliation）、不可续期的预算时钟以及自有进程树清理均归属各自的实际所有者。可选集成如实报告真实可用性与支持的操作；不支持的能力必须显式失败。

## 尚未跨越的边界

- 基准评分须有冻结负载与候选对应的原作业证据。真实 GPU 性能与模型质量须在所选目标上实测。
- 持久化的设计策略与来源材料不同于可执行的可信人工门禁；通用 Repeat 与不受支持的混合图仍属独立演进范围。
- 真实服务恢复、原生平台行为、模型效果以及真实 GPU 负载与性能需要各自独立的实测证据。
- 源码检查、安装后 wheel、线上常驻服务、真实模型与实验表现以及候选自身触发的 CI 各自认证不同范围，不能互相替代。

请配合使用[任务索引](../README.zh-CN.md)、[源码所有权地图](architecture/module-map.md)和[组件变更协议](architecture/component-change-protocols.md)。切勿将凭据、运行期数据或特定机器路径写入公开文档。
