# 源码模块与职责

[English](../../architecture/module-map.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

`src/ergora/` 下有 14 个顶层 Python 子包。两个 CLI 启动入口均调用 `ergora.interfaces.cli:main`。

|子包|职责|
|---|---|
|[agents](../../../src/ergora/agents/)|后端适配、叶节点准入、图分派、原始 Agent 运行与绑定来源的审查请求|
|[autopilot](../../../src/ergora/autopilot/)|带检查点的运行、配置、操作决策与交接|
|[configuration](../../../src/ergora/configuration/)|项目登记、角色绑定与可信验证配置|
|[definitions](../../../src/ergora/definitions/)|Agent 结果模式、版本化 Agent、工作流和 Skill，以及授权、清单与提示词渲染|
|[evidence](../../../src/ergora/evidence/)|可移交证据校验、原始 Agent 与作业证据与 MCP 清理|
|[execution](../../../src/ergora/execution/)|已登记候选固定检查及其执行器|
|[graph](../../../src/ergora/graph/)|就绪节点调度、有界 LoopNode 与 STOP 围栏|
|[improvement](../../../src/ergora/improvement/)|记忆、评估、复盘候选及研究|
|[interfaces](../../../src/ergora/interfaces/)|CLI 解析、HTTP 路由、TUI 与传输层展示|
|[issues](../../../src/ergora/issues/)|只读 GitHub/GitLab API 客户端、来源身份校验与 `ergora ops github` 检查|
|[operations](../../../src/ergora/operations/)|备份、恢复与工具诊断|
|[review](../../../src/ergora/review/)|审查材料、审查 DAG 与源码包|
|[runtime](../../../src/ergora/runtime/)|进程监督、预算时钟、GPU 租约与 local/k8s 作业运行器|
|[storage](../../../src/ergora/storage/)|原子文件与 SQLite 状态、锁与内容身份|

## 图执行

`graph.kernel.RoundPlan` 校验冻结的依赖图，区分嵌套工作流的进入和完成，解析叶节点依赖、受阻输出与修订范围。`RoundFrame` 绑定端口并跟踪已完成、等待和运行中的节点。`run_round` 按清单顺序分配空闲并发名额，在两次提交之间检查 STOP，返回前等待工作线程池结束。

独立工作流由 `agents.workflows.graphs` 启动和恢复。`agents.workflows.graph_bindings` 应用选定策略，`agents.workflows.graph_inputs` 重建叶输入，`agents.workflows.graph_execution` 预留并结算节点。`agents.workflows.graph_routes` 持久化操作员决策，`agents.workflows.graph_verification` 执行固定检查的原始截止时间。离线检查通过 `agents.workflows.graph_inspection`、`agents.workflows.graph_recovery` 和 `agents.workflows.graph_followup` 核验原始记录。Autopilot 向同一协调器提供自己的回调。

## Agent 调用与进程所有权

- `agents.attempts.run_admission` 检查角色与输入，`runs` 调用后端，`agents.attempts.run_records` 发布尝试产物，`run_inspection` 负责读取。`agents.sessions.session_dispatch` 在启动 `agents.sessions.session_worker` 前预留每个回合。`agents.sessions.session_records` 和 `agents.sessions.continuations` 核验原始授权和父回合。
- `agents.mcp.scope` 冻结读取授权。`agents.mcp.server` 中的标准输入输出服务打开 `agents.mcp.view.ResourceView`，由资源、分页和搜索模块限制字节数。`agents.mcp.audit` 核验实际投递的字节范围，`agents.attempts.run_delivery` 将其绑定到原始尝试和时限。
- `agents.repository.repo_views` 发布描述符。`agents.repository.git_object_store` 经常驻工作进程读取 Git 树，`agents.repository.git_proxy` 验证套接字客户端。Git 配置与对象探测共用 `evidence.git_commands` 回收子进程，并使用 `storage.git` 的离线命令和流量限制。
- `runtime.process.processes` 管理命令生命周期。`process_identity` 核验进程代次，`process_tree` 回收后代，`process_streams` 限制输出观测。Linux 通过 `subreaper` 与 `subreaper_child` 完成启动握手和清理回执。`detached_spawn` 保持启动线程存活。`windows_command` 将子进程加入 Job 后才发送输入。

## Autopilot 分派与证据

在 `autopilot` 中，`state._store` 负责带版本校验的 SQLite 更新。`inputs._snapshots` 冻结操作员输入，`inputs._grants` 核验外部产物，`inputs._views` 选择各叶节点可读的资源。`dispatch._dispatch` 恢复尚未发送的尝试。对于新任务，`prompts._staging` 准备输入，`prompts._tickets` 预留原始授权，`dispatch._invocation` 在协调锁外调用后端。

[工作区采集](../../../src/ergora/autopilot/workspace/receipts/capture.py)汇总 Git 观测、投递文件和独立验收结果。`workspace.receipts.seal` 核验回执与报告。`workspace.execution.rollback` 在重置前保留被放弃的提交。`storage.git` 负责有界 Git 命令，`storage.git_repository` 解析可信可执行文件和 Git 元数据。

`settlement._preverify` 在锁内结算前核验原始回执。`settlement._settlement` 推进试验，`settlement._decisions` 应用操作员决策。`attempts._completion` 为观察者与交接读取方核验最终决策。[交接核验](../../../src/ergora/autopilot/exports/_handoff_receipts.py)将原始生产节点与已验收的清单及选定尝试绑定。

## 外部操作持久化

`storage.state.State` 以 WAL 模式打开 SQLite，启用 `synchronous=FULL`、外键和显式事务。`autopilot.state.external_ops` 使用已有的 STRICT 表 `external_operations`。第一个短事务以 `BEGIN IMMEDIATE` 开始，提交运行、叶节点、尝试、唯一操作键、请求摘要、提供方、进程身份（PID、启动时间和系统启动 ID）及写入版本。初始状态为 `waiting_external`，句柄为空。第二个短事务绑定返回的句柄，并转为 `running_external`。所有提供方调用都在事务外进行。

运行在 WAITING_EXTERNAL 期间保留原派发记录。每次更新先核对操作状态和版本，再递增版本。仅在缺少句柄时，恢复流程才会限次调用 `lookup(operation_key)`。观察到终态后，状态和结果同时提交。图仍会核验原始作业回执、产物和 GPU 释放证明。人工决策和审计事件也在同一事务内提交。对于因外部排队作业主动挂起的工作区执行器，`autopilot.dispatch._external_wait` 统一负责原子挂起事务、暂停提交核验、暂停前证据继承、恢复上下文与观察者计量。[处理不确定的提交](../operations/autopilot.md#分离执行与作业恢复)

## 数据与依赖边界

`data/` 保存打包资源。其中包括内置预设和位于 `data/presets/skills/` 中的 Skill 库。CI 检查模块、顶层子包和目录三个层次的依赖环，将入口 `__main__.py` 与根目录公共模块分开计算。`storage` 和 `runtime` 均不导入其他 Ergora 子包。[组件变更协议](component-change-protocols.md)

从 `ergora.runtime.jobs` 导入 `JobSpec`、`JobHandle`、`JobObservation`、`JobArtifacts`、`JobState`、`JobRunner` 和 `get_job_runner`。选择 `local` 或 `k8s` 时才加载对应实现。

`agents.review_requests` 将源码材料包绑定到 Agent 运行。由 `evidence.agent_sources` 读取产物，`definitions.agents` 校验结果。自动驾驶通过 `autopilot.attempts._agent_receipts` 核对 Agent 回执，通过 `autopilot.policy.benchmark` 对作业证据评分。

[agents/workflows/flow_map.py](../../../src/ergora/agents/workflows/flow_map.py) 解析原始流图生产者，核验源码与基线摘要。[agents/tools/workflow_tools.py](../../../src/ergora/agents/tools/workflow_tools.py) 在调度前将已安装工具绑定到显式授予的能力和唯一选定的根请求。[execution/process_monitor.py](../../../src/ergora/execution/process_monitor.py) 监控固定检查进程及其后代。

[autopilot/coordination/_session_projection.py](../../../src/ergora/autopilot/coordination/_session_projection.py) 负责按同一快照投影运行态与共享运行时间/冲刺/测量次数授权核算（通过 `autopilot.coordination.engine` 暴露），[interfaces/terminal/session_cli.py](../../../src/ergora/interfaces/terminal/session_cli.py) 仅处理命令行解析与终端格式化，不新增会话 ID 或数据表。[operations/_search_path.py](../../../src/ergora/operations/_search_path.py) 负责探索路径轨迹投影与静态转义 HTML 面板渲染（复用 `definitions.evidence_report.render_static_html_document` 及基于目录描述符固定的 `storage.assets.write_atomic_bytes_at`），并与 [operations/surface_telemetry.py](../../../src/ergora/operations/surface_telemetry.py) 一同经由 [operations/rsi_observability.py](../../../src/ergora/operations/rsi_observability.py) 暴露。[scripts/ci/release_deploy.py](../../../scripts/ci/release_deploy.py) 负责在分离工作树中构建可复现 wheel，并校验隔离 `site-packages` 来源、wheel `RECORD` 与复制模式本地或 SSH 部署。
