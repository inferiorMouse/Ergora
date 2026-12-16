# 组件变更协议

[English](../../architecture/component-change-protocols.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

本页供修改 Ergora 仓库的 Agent 与维护者使用。开始改动前，请先按根目录的[协作规则](../../../AGENTS.md)恢复当前计划，再从下表选择对应的变更组件。用户的安装与日常运维仍以[任务指南索引](../../README.zh-CN.md)及各领域指南为准；本页不重复列举命令参数。

## 选择实际变更点

| 变更内容 | 首先阅读的所有者与真实消费方 | 章节 |
| --- | --- | --- |
| 角色调用哪个模型或 CLI | `configuration.catalog`、`configuration.bindings`、`agents.backend_adapters.registry`；消费方 `agents.attempts.run_admission` / `agents.runs` / `agents.attempts.invocation` | [Agent 与外部来源](#agent-与外部来源) |
| 工单平台与原始 PR/MR 关联 | `issues.backends`、`issues.identity`；消费方 `issues.application`、`issues.writebacks`、`review.sources` | [Agent 与外部来源](#agent-与外部来源) |
| 角色、专长、嵌套模板、Skill/MCP/上下文 | `definitions.agents`、`definitions.workflows`、`definitions.bundles`、`agents.mcp.scope` / `agents.mcp.view` / `agents.mcp.audit` | [定义与完整资源](#定义与完整资源) |
| 项目配置、持久化格式或数据库迁移 | `configuration.projects`、`configuration.registrations`、`configuration.validation`、`storage.state` 及对应领域消费方 | [配置与持久化格式](#配置与持久化格式) |
|图执行、取消与恢复|`graph.kernel`、`agents.tools.workflow_tools`、`execution` 与 `runtime.jobs`|[执行与证据](#执行与证据)|
| 项目记忆、Skill、评测、调研或复盘 | `improvement` 领域所有者、`definitions.skills` 与 `definitions.workflows` | [改进与可选工具](#改进与可选工具) |
| CLI、HTTP 或页面交互 | `interfaces.cli`、`interfaces.http.web`、`data/console`，均调用同一套领域用例 | [交互入口](#交互入口) |
| 安装、升级、平台脚本或校验门禁 | `scripts`、`tests` 以及显式 CI 分组 | [脚本与检查](#脚本与检查) |

在新增、修改或删除任何实现之前，先沿一条真实的“配置 → 构造 → 调用 → 结果 → 恢复”链路梳理代码，记录可观测行为、调用方与既有替代接口。特定实现的配置、初始化与行为保留在其所有者内。既有共享契约已足够时直接实现即可；仅当存在真实可互换实现且尚无契约时，才为该家族设计构造或执行接口。普通数据分支、数学分支或单一实际扩展函数并不因此需要引入抽象基类（ABC）。新建文件应封装具体的调用义务，而不应只是把单个调用包一层转发。

若属于保持行为不变的重组，必须保留既有配置、持久化格式以及故障/恢复语义；算法或能力扩展需要独立的可验收切片。开发阶段应直接向当前接口收敛，先迁移真实消费方，再清理失效分发和仅用于兼容旧接口的测试。原始记录保留其真实身份；当缺乏当前读取器时应显式报告限制，而不是补回旧执行路径。每一处守卫都必须对应外部输入、持久身份、资源或并发场景下真实可达的故障，并在真正拥有该不变量的边界处处理。

## Agent 与外部来源

共享的 Agent 后端接口为 [AgentBackend](../../../src/ergora/agents/backend_adapters/base.py)，`agents/backend_adapters/registry.py` 中的后端注册表负责选择。`agents.attempts.invocation` 调用此接口并解析进程结果。Agent 结果的 schema 定义与校验由 [definitions.agents](../../../src/ergora/definitions/agents.py) 负责。扩展真实后端时：

1. 实现原生命令拼装、stdin 投递、结果提取、诊断信息以及实际支持的模式。若支持归档或会话续接，应在接口下补充原始会话身份与资源恢复。当 [CommandBackend](../../../src/ergora/agents/backend_adapters/command.py) 的 `stage-json` 已能满足需求时，优先复用既有的可配置命令入口。
2. 在家族工厂中注册，并在需要时于[组件目录](../../../src/ergora/data/components.json)中声明配置字段、角色能力与平台支持；可选 SDK 仍保留在 extras 或独立工具环境中。`agents`、任务调度、CLI 与页面继续通过共享接口调用，不按新后端名称新增第二条分发分支。
3. 在既有 [Agent 测试](../../../tests/test_agents.py) 的真实构造与协议接缝处验证变更模式，覆盖真实故障路径而非仅做字面 `argv` 断言。将 `available`、凭据存在性、模式准入、实际调用与业务验收分别记录；不支持的模式必须显式失败。跨后端审查属于偏好策略，回退时必须保留真实原因。

工单来源使用 [IssueBackend](../../../src/ergora/issues/backends.py) 及其家族工厂；[来源身份模块](../../../src/ergora/issues/identity.py)负责 API 基址、仓库命名空间与编号/`iid` 的规范化。原生 ID、仓库局部编号与完整正文不得互换或截断。通过[工单测试接缝](../../../tests/test_project_issues.py)校验分页、漂移、原生响应与可达错误；显式同仓 PR/MR 采集由[审查来源所有者](../../../src/ergora/review/sources.py)负责，用法见[审查材料指南](../review/materials.md)。该路径只读取原生仓库/请求观测与完整本地 Git 对象；分叉仓库（fork）、远端源码搜索、自动评论以及已合并 GitHub PR 采集仍不支持，既有候选关联也不能替代来源采集。

只读采集与外部写入必须分离处理。新增评论或标签操作属于 [issue_writebacks](../../../src/ergora/issues/writebacks.py) 的领域动作契约，必须保留原始 intent/attempt/receipt 与未知状态对账；平台协议细节留在 `IssueBackend`。在缺乏明确写入需求与既有授权时，仅实现本地报告，默认不发评论、不审批、不合并。

## 定义与完整资源

静态定义、schema 与内置 preset 位于 `data/presets` 与 `data/schemas`；定义库与编译归属[工作流定义所有者](../../../src/ergora/definitions/workflows.py)与[完整发布包所有者](../../../src/ergora/definitions/bundles.py)。若变更仅涉及角色、专长、既有后端选择、串并行图关系、Skill 与上下文，优先通过[Agent 定义编辑与修订](../definitions/agents.md)以及[工作流组合](../definitions/workflows/compose.md)完成，无需修改 Python 源码。

已发布的 ID、版本、摘要与清单均属不可变契约。内容变更应提升当前发布包的发布版本号并同步更新实际引用与目录，避免与已发布身份冲突。源码中每种当前语义行为保留唯一的发布包与执行入口；已存储对象与冻结输入保留原始身份，不为其增加旧运行时路由。完整资源涵盖正文、全部 Skill 文件、普通附件、目录结构与可执行位，其身份通过原始预览、已接受候选与发布链路核验。应复用 `DefinitionLibrary` 与 `asset_trees`，不要再实现第二套复制器、摘要计算器或发布器。

子实例读取全部祖先 Skill 与上下文，同时权限逐层收紧；追加材料不会赋予任何工具或网络权限。当新增资源需要更高权限时，应在同一配置修订中联合调整所需父节点与子节点并重新预览，而不是绕过父模板。既有编译与资源所有者会校验重复 Skill 名称、路径、附件与容量上限。仓库根目录的 `AGENTS.md` 仅指导源码协作，不会自动转化为模板运行授权、MCP 配置或上下文资源。

新增 preset 需通过[既有的冻结与安装回归测试](../../../tests/test_presets.py)保护旧定义与新发布包的完整性；编译变更需通过[组合测试](../../../tests/test_workflow_definitions.py)验证实际的继承、引用与图消费方。单个叶节点的 `prepare/run-input` 不会自动运行前置节点或收集上游端口。[独立工作流图路径](../definitions/workflows/compose.md#运行独立工作流图)仅准入受支持的只读图；正式执行则遵循原有选定路由与候选要求。普通提案不会自动成为正式候选审批。

## 配置与持久化格式

[catalog](../../../src/ergora/configuration/catalog.py) 读取组件元数据；[bindings](../../../src/ergora/configuration/bindings.py) 校验家族绑定；[projects](../../../src/ergora/configuration/projects.py) 拥有项目修订版；[registrations](../../../src/ergora/configuration/registrations.py) 拥有正式项目登记以及向原生配置的投影。新增可配置变量时必须明确说明默认值、旧配置缺省语义与真实读取方；不要为了迎合测试将合法配置锁死为单一默认值。

结构校验使用 [validation](../../../src/ergora/configuration/validation.py) 及对应版本化 schema；跨字段规则、内容身份与生命周期约束留在领域所有者中。定义编辑所用的 JSON/YAML 沿用原有的严格转换器；YAML 只是定义输入语法，不是可执行的 Python 配方，也不允许任意导入。二进制附件保留原始字节；摘要算法、规范 JSON、原始文件 SHA、可执行位与完整 Git OID 各自遵循原有契约，不能混并为所谓“通用哈希”。凭据只允许通过环境变量引用，绝不写入配置快照、提示词、报告或示例。

SQLite 仅通过 [State](../../../src/ergora/storage/state.py) 与所属领域事务访问；持久化语义变更必须评估 schema 版本与旧写入程序隔离、备份、恢复和回滚。索引库、原始意图与外部训练记录亦各有独立文件契约，SQLite 迁移不会隐式重写它们。通过[迁移测试](../../../tests/test_state_migrations.py)、[备份测试](../../../tests/test_state_backups.py)及对应 schema/领域测试接缝验证真实兼容性；新增普通配置字段并不自动需要建新表或迁移全部历史数据。

## 执行与证据

就绪节点调度见 `graph.kernel`，工具准入见 `agents.tools.workflow_tools`，后端句柄见 `runtime.jobs`。登记检查使用 `execution.fixed_check_jobs` 和 `execution.process_monitor`。

发送作业前持久化尝试记录和原操作标识。应答丢失后，通过原句柄与产物核对状态。取消或恢复时保留原截止时间，确认后代进程已清理。提出性能结论前应核验确切的候选、基线、负载、配对测量与质量结果。[有界轮次](../training/controllers.md)

本仓库不拥有目标训练框架的优化器、模型、数据集、损失函数或前向计算实现。在目标项目中开发或重构时，应先查明该项目的原生组件构造与训练/检查点调用，再在**实际组件目录**中编写局部协议：可扩展接口与配置、张量/样本/掩码/归一化/状态义务、不可隐式改变的算法或数据语义、调用/资源/恢复要求、最小数值/梯度/并行校验以及既有示例与基类位置。协议应写入目标项目自身的文档与目录；Ergora 模板不会自动生成这些协议，也不会直接修改未授权的业务仓库。

选择目标项目的真实扩展接缝，并保留其归一化、通信、参数与恢复义务。核实所选接口在目标项目源码中确为现行接口；已废弃的兼容层不是新的扩展点。这些控制平面协议不引入任何生产训练器依赖。

## 改进与可选工具

生成、检查、采纳及回滚分别使用原记忆、Skill、复盘和评估模块，恢复时使用原冻结输入。

调研来源、镜像记忆与原生内核工具分别在 `research`、`memory` 与 `kernel` 中拥有各自的真实选择与生命周期所有者。这些领域并未统一塞进同一个抽象基类或插件总线。修改前先核查现有支持与真实消费方；确需多实现接缝时，应在各自家族内定义独立切片，而不要在调度层引入万能工具分发器。可选工具的声明、安装状态、原生身份、认证、支持的操作与实际执行必须分开报告；不可用时应指出具体缺口，不得假装成功。

## 交互入口

[CLI](../../../src/ergora/interfaces/cli.py) 与 [HTTP](../../../src/ergora/interfaces/http/web.py) 仅负责解析传输输入并调用同一套应用用例。领域身份、权限、评分、发布与恢复留在各自所有者内，页面不得复制这些状态机。`data/console` 遵循既有视图接口；已由 schema 或组件目录驱动的字段应直接复用元数据，不要再硬编码第二份选项表。

页面的异步读取必须保留项目、控制目录、视图生命周期与选择代际；迟到响应不得覆盖更新的选择。写操作请求必须显式提交，失败或未知状态不得自动重试；同源策略与请求头契约必须保持完整。索引读取、完整正文读取、下载与真实运行各自如实标明覆盖范围。界面协议变更通过既有 HTTP/DOM 测试接缝验证；实际布局或交互问题使用浏览器核查，无需为文案微调增加模型测试。

## 脚本与检查

修改测试前，先读[测试规范](testing.md)和[测试目录规则](../../../tests/AGENTS.md)。

安装与升级遵循既有 [scripts](../../../scripts) 入口、固定工具身份以及[安装指南](../install/linux.md)。参数、路径、空格处理、平台选择、旧环境保留与原始意图恢复都属于真实接口；子进程必须使用 `argv` 传参，凭据仅通过环境变量引用继承。仅在 Linux/WSL2 上受支持的执行路径不得标注为原生 Windows 支持；当前容器边界也不得标注为 Agent 之间的操作系统级隔离。

根据变更行为从[既有测试](../../../tests)与 [scripts/ci/run.py](../../../scripts/ci/run.py) 中选择对应的显式分组。仅当新测试文件对应独立接缝时，才将其登记到 [Linux 分组清单](../../../scripts/ci/linux-groups.json)；不要为单一功能增设重复的 CI 作业。仅针对潜在的静默身份错绑、结果丢失、错误重发或恢复/资源/并发故障补充最小回归测试；普通运行即能明显暴露的错误、提示词措辞以及简单镜像实现的断言不应扩张测试矩阵。删除测试前，先确认是否已有真实接缝覆盖其独特风险。

需要确认安装行为时，请构建并安装新的非 editable wheel，核实实际从 `site-packages` 导入后再运行对应的原始测试；源码通过与安装态通过应分别记录。纯文档或机械性改动只需检查相关链接、格式与完整 diff，无需重复运行未受影响的模型、训练或全量回归套件。最后按根目录规则更新计划与交付记录，采用项目自身模板以及[审查指南](../review/invoke-and-aggregate.md#选择审查范围与粒度)所述的综合集成/合并审查，并保留精确的源码/配置/产物身份与未测范围；只有新候选自身触发并完成的适用 CI 才能认证该候选。
