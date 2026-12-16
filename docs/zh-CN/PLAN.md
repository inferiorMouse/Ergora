# 当前实现与交付计划

[English](../PLAN.md) · 简体中文 · [文档索引](../README.zh-CN.md)

修改仓库前，请先阅读根目录的[协作规则](../../AGENTS.md)、本页以及当前活动交付记录，并与实际分支、工作树和近期提交核对一致。历史决策与历史结果只保留其原始适用范围，不能用来证明当前功能或当前候选已通过验收。

## 当前交付

[在线读取与事件回放](delivery/graph-execution.md#在线读取与事件回放)在 SQLite 读取失效后重试，并按固定序号上限分页读取事件。所选 Linux 源码测试通过 640 项，跳过 183 项。依赖 Git 的集成检查和外部保密规则检查仍待完成。

[图执行与恢复](delivery/graph-execution.md#排障运行控制)保留准入时的角色分类，向间接依赖节点传递当轮作业测量，并在取消同级任务前核验诊断停止信号。本地源码验证覆盖精简重试、输入准备后的暂停和发布恢复。依赖 Git 的集成验证仍待完成。

[实验记录](delivery/graph-execution.md#实验记录)支持跨状态只读检查、零令牌故障提示和独立复核的工作区经验。本地替代程序已生成原生回执，用于核验分诊准入和后续完成率。集成仍需执行依赖 Git 的检查，并核验有代表性的真实回执。

[故障回放与进度](delivery/graph-execution.md#故障回放与进度)已覆盖冻结的叶节点 Skill、工作区捕获只读核验和事件正向分页。七项本地回放全部通过。审核重试保留上次尝试的标识，空间不足时在分派前拒绝。[故障决策](delivery/graph-execution.md#故障决策)支持暂存改动、隔离核验、人工选择、复发评估和显式回退。宿主支持签名回执、核验中断恢复，以及按当前记录标识回退。八组源码检查通过 423 项，跳过 188 项依赖 Git 的用例。

[工作流角色绑定](delivery/graph-execution.md#工作流角色绑定)现按传递依赖解析。源码验证通过 469 项，另有 460 项依赖 Git。NFS 实测确认，原生排他重命名不可用时仍可发布文件和目录。

[资源与恢复测试](delivery/graph-execution.md#资源与恢复测试)现使用生成的输入检查字节交付与运行持久化。文档目录中的源文件也计入代码预算。Linux 源码验证通过 4,606 项，跳过 20 项。

[Agent 执行与进程所有权](delivery/graph-execution.md#agent-执行与进程所有权)已分离执行与检查职责。五个目标模块均低于 600 行。Linux 源码验证通过 4,307 项，跳过 20 项。

[Autopilot 分派与工作区证据](delivery/graph-execution.md#分派与工作区证据)现使用统一的有界 Git 执行器，并依据冻结记录与原始尝试核验交接。Linux 源码验证通过 4,357 项，跳过 21 项。

[并发恢复](delivery/graph-execution.md#并发恢复)现可在多个写入方竞争时保留分离作业的执行进程身份、STOP 请求和已提交的叶节点结果。最终复测的八组 Linux 源码测试通过 686 项，跳过两项。

[图执行协调](delivery/graph-execution.md#共享图执行协调器)统一了独立执行与 Autopilot 的依赖和恢复规则。自定义优化与基准工作流可以自行命名叶节点。Linux 源码测试通过 4,347 项，跳过 21 项。

[分离作业](delivery/graph-execution.md#分离作业)支持按操作键恢复与人工处置。Linux 源码测试通过 4,341 项，跳过 21 项。

[运行记录](delivery/graph-execution.md#持久化运行记录)已切换到 SQLite WAL。本地恢复验证通过。Linux 源码测试通过 4,311 项，跳过 21 项。

[运行回执](delivery/graph-execution.md#运行回执)现在固定统一的提示布局和结构化工作区路径。Linux 源码检查通过 4,322 项，跳过 21 项。

[复核与恢复](delivery/bundled-presets.md#复核与恢复)已通过本地源码检查。跨轮阻断问题必须核验后才能自动验收。只读重试保留原始证据和用量记录。

[预设目录集成](delivery/bundled-presets.md#预设目录集成)通过本地 14 组、共 1,248 项源码测试，覆盖技能上限、审查分片与工作区恢复。

[七项预设](delivery/bundled-presets.md)将优化报告模板和流图分析改为按需挂载的技能。[迁移指南](delivery/retired-presets.md)

开发与排障闭环可按叶节点选择[合并请求精简技能](delivery/bundled-presets.md)。

审查分片、离线预检和工作区恢复已通过[源码集成检查](delivery/foundation-hardening.md#审查与工作区集成)。

中断后，自动驾驶可封存写入节点留存的证据，并在只读节点暂时断流时重试一次。[恢复检查](delivery/graph-execution.md)已在本地通过。

自动驾驶封存[提交变化和审查读取覆盖范围](delivery/graph-execution.md)，豁免硬性变更预算需要有记录的人工决定。

审查者可[拆分大型本地差异](review/materials.md#拆分大型审查)，并查看测试质量提示。参见[源码检查](delivery/foundation-hardening.md#离线审查计划)。

[架构检查](delivery/foundation-hardening.md#架构边界)覆盖跨包私有导入、核心调度与预设隔离、模块行数上限、过期标记及 SQLite 版本写入归属。

自动驾驶支持跨运行工程复审、补丁索引和三种冻结源码视图的按需读取。

工程审查支持冻结[离线预检证据](delivery/bundled-presets.md#工程审查)，并可建议附加安全技能。

工程审查要求每个 P0/P1 写明触发条件。响应不完整或批准结论矛盾时无法通过验收。

自动驾驶支持大 UTF-8 上下文文件，固定显式盲提案摘要，并报告连续实测未推进的轮次。是否继续分叉实验由操作者决定。

可用 `ergora ops aggregate-evidence` 汇总本地归档。审查节点可按证据索引独立读取已封存的工作区文件。

准入展示各后端的沙箱并拒绝不完整的提供方路由。观察器核验仓库读取交付，统一缓存令牌计数。

工程审查支持轮换四个模型分配。优化审查支持[更长的反馈和按目录采样的证据](delivery/graph-execution.md#审查证据恢复)。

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

仓库的 Ruff 检查已覆盖 Python 示例，并检查评估、复盘和 RSI 策略模块的复杂度。Autopilot 时序测试使用注入的时钟核对重试耗时，并在驱动器结算之前核实原生进程的取消结果。[源码交付记录](delivery/foundation-hardening.md#评估模块规范与-autopilot-时序)

监管者对话将批准操作绑定到显示的决策 ID。CLI 和 HTTP 预览报告所选叶节点的实际绑定。移除定时调研和自动 Skill 搜索后，仍可手动调研与评价 Skill。Linux 源码验证通过 2,047 个不同用例，跳过 2 个。[交付记录](delivery/graph-execution.md#操作者决策与执行路由预览)

早期超时实现会在准入时记录逐叶硬时限、空闲时限及其来源，并在并行审查和同轮重试中沿用原始授权。当时选定的 268 项测试全部通过。[交付记录](delivery/bundled-presets.md#逐叶超时授权)

Autopilot 将完整轮次和局部修订前的轮次快照存入按摘要寻址的不可变文件。归档 50 轮的存储测试中，当前状态文件为 27,967 字节。恢复运行和核验交接包时都会核对归档的原始字节。[交付记录](delivery/graph-execution.md#不可变轮次归档)

任务 MCP 可授予外部制品的分页读取和有界只读查询权限。选定的 191 项 Linux 源码测试及另行运行的 106 项架构和 CI 检查全部通过。[交付记录](delivery/foundation-hardening.md#外部制品查询)

本地制品句柄通过分块摘要表绑定外部文件。任务 MCP 的快照分页读取复用同一个校验器。选定的 Linux 源码测试通过 374 项，跳过八项可选集成测试。[交付记录](delivery/foundation-hardening.md#本地制品句柄)

维护者可在发布前检查并更新内置定义的版本与摘要引用。原生会话包和存储观测数据共用规范 JSON 编码器。[交付记录](delivery/bundled-presets.md#同步内置定义)

基准诊断提示词标明原始标准输出和冻结候选集的摘要。测量评审节点收到提议卡片的摘要，独立核查物理证据后决定是否批准。评审节点还收到用于跨轮比较的种子测量值与评分窗口。已验收的交接包提供核验后的停止原因和当前最优候选。[交付记录](delivery/graph-execution.md#基准轮次反馈与交接)

审查恢复在重试前核对原始执行记录。材料包准入向审查节点提供冻结的上下文，并标记声明其他提交的检查日志。选定的 832 项源码测试全部通过。[源码交付记录](delivery/bundled-presets.md#审查恢复与源码证据)

集成候选 `2659786c` 的双语站点与 Linux wheel 已通过本地验证。严格构建生成 80 对页面。六个安装态测试组共通过 3,340 项、跳过 22 项，完整收集的 3,362 项各运行组之间无遗漏或重叠。Ruff、Pyright 和独立安装冒烟检查通过。[交付记录](delivery/site-and-wheel.md) 两种语言的页内链接均已核对，能到达对应章节。

[可移植性修复记录](delivery/site-and-wheel.md#图输入验证与-supervisor-关闭)记录了六个图用例的文件打开次数减少 56%，并验证了 Supervisor 清理套接字与 PID 文件期间的关闭确认。选定的八个 Linux 源码测试文件共通过 707 项，跳过一项原生平台测试。修复后源码在托管 Linux 和原生 Windows 上的结果仍待验证。

[专家基准测试](operations/autopilot.md)根据原始作业回执重算配对测量值。图内各叶节点按各自读取权限共享冻结附件。已完成的运行可用于[只读观察与独立工作流回放](improvement/retrospectives.md)。[源码地图](architecture/module-map.md)列出公开作业接口及无环子包图中的职责归属。

[预设目录](delivery/bundled-presets.md)现有七项预设。模板编写节点和必需的审查节点继承同一份可编辑的根级技能。独立审查与候选检查参见[开发执行变更记录](delivery/development-runtime-removal.md)。[作业运行器](delivery/job-runners.md)和[提示词度量](delivery/autopilot-prompts.md)保留先前验证的原范围。

## 必须保留的契约

历史开发记录保留原始运行的计划审批、候选、可信检查和独立审查。静态定义继续保留完整的祖先资源继承与逐层收紧的权限边界。原始任务、运行与意图标识、先记尝试后发送（attempt-before-send）、未知状态对账（unknown reconciliation）、不可续期的预算时钟以及自有进程树清理均归属各自的实际所有者。可选集成如实报告真实可用性与支持的操作；不支持的能力必须显式失败。

## 尚未跨越的边界

- 基准评分须有冻结负载与候选对应的原作业证据。真实 GPU 性能与模型质量须在所选目标上实测。
- 持久化的设计策略与来源材料不同于可执行的可信人工门禁；通用 Repeat 与不受支持的混合图仍属独立演进范围。
- 真实服务恢复、原生平台行为、模型效果以及真实 GPU 负载与性能需要各自独立的实测证据。
- 源码检查、安装后 wheel、线上常驻服务、真实模型与实验表现以及候选自身触发的 CI 各自认证不同范围，不能互相替代。

请配合使用[任务索引](../README.zh-CN.md)、[源码所有权地图](architecture/module-map.md)和[组件变更协议](architecture/component-change-protocols.md)。当状态、校验结果、架构决策或模块所有权变化时，请同步更新本页与活动交付记录。切勿将凭据、运行期数据或特定机器路径写入公开文档。
