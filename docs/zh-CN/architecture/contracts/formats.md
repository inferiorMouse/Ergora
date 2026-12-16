# 结构化格式与校验所有者

[English](../../../architecture/contracts/formats.md) · 简体中文 · [文档索引](../../../README.zh-CN.md)

共享结构采用 JSON Schema Draft 2020-12，核心结构校验由 `ergora.configuration.validation` 基于 `jsonschema==4.24.0` 完成。业务 API 接收并保留普通 Python JSON 值；校验过程不做类型强转、不自动注入 schema 默认值，也不通过 Pydantic dump 重新编码。当前调用链路参见[架构概览](../current.md)。格式版本、定义语义版本、项目修订号与内容摘要分别标识不同事实，不可互相替代。

## 当前格式与职责

| 输入 / 结果 | 结构来源与版本 | 业务职责 |
| --- | --- | --- |
| 内置分层与组件目录 | `data/components.json`，目录 `schema_version: 1`；配置按 Draft 2020-12 解释 | `configuration.catalog` 拥有内置目录与展示投影；不运行外部插件 |
| 角色与受支持工具绑定 | 上述配置；项目 v1 中的绑定沿用既有独立无版本 `{tool, ...}` 格式 | `configuration.bindings` 委托给实际所有者：`agents.attempts.invocation` 校验角色/能力，`improvement.kernel` 校验原生路径，`issues.backends` 校验 tracker 连通性；其他支持层校验 schema 与 ReMe URL/环境变量名；共享结构校验 |
| 指定工单观测 | `data/schemas/issue-observation.json`，独立于任务与请求版本 | `issues.backends` 校验原生响应与完整原始字节摘要；`issues.application.show` 附加固定项目修订号、配置摘要与观测时间。`source` 包含完整 API 基址、命名空间与编号或 `iid`，原生 ID 单独存入 `issue`；正文属于 `context_only`，`show` 既不写入表行也不派发工作。`ETag` 与更新时间不构成写入 CAS |
| 工单快照与显式上下文关联 | `issues.identity.validate_snapshot`、`issues.snapshots` 所有者与 `issues.application._LINK` 在统一 SQLite 基线表上校验严格领域记录 | 快照 SHA 对不含 `observed_at` 的完整观测及其对应 tracker 绑定的 UTF-8 规范 JSON 计算摘要；首次观测时间单独存储。关联记录固定快照 SHA、任务 ID 与原始创建意图/编译 SHA；`created_revision` 为项目修订号，`operator_asserted_context` 不授予执行权。离线备份在不解析当前凭据或原执行目录的前提下校验记录、列、摘要与引用 |
| 显式候选评论 | `issues.writebacks` 中的严格领域 v1 意图/尝试/结果与观测契约；统一 SQLite schema 2 包含其两张专用表 | 固定正文与范围绑定原始工单来源、任务/创建/运行/候选/导出；意图 SHA 还包含准备行为者与项目历史。逻辑范围全局唯一；重新准备或新请求 ID 不会重发，已提交尝试不再留出新 POST 槽位。只有完整原始 201 响应中受支持的目标、作者、完整正文及已保存结果才构成已确认（acknowledged）；后续观测绝不能证明原始尝试 |
| Agent 结构化结果 | `definitions.agents.result_schema` 生成所选模板角色的必需产物与审查结论；命令信封沿用 `stage-json` | `definitions.agents.validate_result` 用同一 schema 校验实际输出，保留非空摘要/产物并拒绝多余字段；进程成功不等于正式验收通过 |
| 静态 Agent 定义包 | `data/schemas/agent-definition.json`，严格整数版本 `1`；定义库所有者校验索引 | `definitions.agents` 校验功能/后端、包内资源与精确版本；离线备份按索引→对象→资源链路核验，不增设新数据库表，也不授予运行时准入 |
| 静态工作流定义包与预览 | `data/schemas/workflow-definition.json`，严格整数版本 `1`；预览与授权均为严格整数 `1` | 支持在 `reviewer` 节点上可选声明 `required`/`advisory` `review_requirement`、独立操作节点与根 `completion`；`definitions.workflows` 校验精确引用、端口/有界 DAG、完整祖先材料/权限与预算。预览保持 `executable: false`；`definitions.bundles` 逐包发布且不附带执行权限 |
| 完整静态清单、叶输入与 MCP 作用域 | `composition-manifest.json` / `composition-input.json` / `task-mcp-scope.json` | 固定完整包目录树与已接受预览，包含精确材料与来源；`definitions.workflows` 拥有冻结与核验，`agents.attempts.run_admission` 拥有调用准入，`agents.mcp.view` 仅投递本次调用的固定资源；导出包不会改变静态 `execution_authorized: false` |
| 离线任务交接包 | `task-handoff` ZIP、清单与去重 blob；`evidence.handoff` 校验完整原始契约 | 组合交接包包含完整 `contract.original_input` 及其规范 SHA。清单容量遵循经校验的原始契约：组合正式准入允许 4 MiB，直接原生交接包允许 1 MiB；blob、总载荷、成员数与包体上限各自独立。核验仅证明内部字节与声明关系一致，不证明来源认证或执行成功，也不能替代执行/控制/Git 备份 |
| 评测输入 | `data/schemas/evaluation-manifest.json`，严格整数版本 `1` | `improvement.evaluation.register` 拥有严格整数版本 `1`、安全/唯一用例 ID、三划分、可信文件解析与指纹；禁止顶层与用例中出现多余字段 |
| 评测器响应 | `data/schemas/evaluation-result.json` 校验计分与无分两种信封 | 计分结果提供有限数值的 `score` 与 `cost`、布尔值 `passed` 与字符串 `feedback`。不可评测结果提供 `outcome: "unevaluable"`、`cost`（有限非负数或 `null`）与字符串 `feedback`。若套件固定了 `execution_identity`，两种响应均会识别该字段，接受分数前先核验并在冻结单位下汇总成本。[评测器协议](../../improvement/skills-and-evaluation.md#skill-候选评价与采用) |
| 离线控制平面备份 | `data/schemas/state-backup.json`，严格整数版本 `1` | `operations.backups` 校验数据库、文件、Skill 与来源身份以及同平台原主目录恢复；CLI 状态命令不会先创建或迁移 `State` |
| 完整项目登记与旧登记导入 | `data/schemas/project-registration.json`；导入规范与旧项目格式复用其属性结构，版本均严格为整数 `1` | `configuration.registrations` 拥有 Git 根目录、角色能力、检查项、修订号以及意图/恢复；`native.registration` 拥有投影路径、原始范围/路径校验与不覆盖发布。每份投影上限 1 MiB；旧来源需为原始运行时可读的 UTF-8 |
| CLI JSON 文件 / Web 请求体 | CLI 保留 `utf-8-sig`（接受 UTF-8 BOM）；Web 保留原有 Pydantic 传输 DTO | 业务绑定与评测复用同一组函数；传输层错误仍由各自入口解释。Agent 与评测器的 stdout 保持严格 UTF-8 JSON，不自动剥离 BOM |
| Skill 元数据与资产、记忆、调研与持久化文档 | 沿用各领域既有格式与 `schema_version` | 原模块在统一 SQLite schema 2 基线上拥有目录、修订号、来源与领域状态，并执行显式 schema 版本校验 |

结构错误统一采用 `CONTEXT at /field/0: REASON` 格式；路径使用 JSON Pointer，将 `/` 与 `~` 分别转义为 `~1` 与 `~0`。缺失字段或多余字段的结构错误指向所属容器对象并在原因中列出字段名。业务错误仍返回具体业务原因，而不把 URL 可达性、文件可用性或评分判断伪装为 schema 规则。

`integer` 要求 Python 层满足 `type(value) is int`，拒绝 `bool` 与 `1.0`，同时复用 `number` 的有限数判定，防止超大整数因类型检查不一致绕过范围约束。各字段各自声明边界；原生工单 ID 与项目修订号仅设正数下界，不预设较小的上界。`number` 保留经原有 `math.isfinite` 判定为有限的 `int`/`float`，拒绝 `bool`、`NaN`、`Infinity` 以及超出该数值表示范围的超大整数，后者会转换为可读的 `ValueError` 而非让 `OverflowError` 中断用例。字段范围沿用原实现（例如 mini 步数 1–1000、成本 `> 0` 且 `≤ 100`）。这比 JSON Schema 默认的“数学整数”解释更严格，外部校验器同样须遵守这些领域语义。

评测清单强制要求严格整数 `schema_version: 1`，拒绝 `1.0`、布尔值及其他任何版本。未知内置目录版本仍在既有加载边界处被拒绝。

## 新增或调整字段

现有驱动的配置结构应在组件配置中统一调整；表单、目录与核心结构校验随包同步生效。跨字段角色能力、凭据、可信文件与审批规则保留在责任模块中；仅增加字段描述不会自动生成 SDK 适配器。测试应覆盖真实输入、失败路径、CLI/API 一致性以及必要的旧身份兼容，而不只是把同一份描述抄写成断言。

引入新格式版本或修改摘要编码时，必须同步设计迁移、旧客户端访问防护与回滚方案；schema 默认值、DTO 强转或二次 dump 都不能替代迁移设计。基础包仅引入 schema 校验栈，Web 和 TUI 集成使用各自的可选依赖。

## 资源限额与原始证据

工作流授权限制静态材料字节数、并发、深度及实例数。准备叶节点时还会执行调用者的 `--max-prompt-bytes` 限制。分派时按冻结的渲染策略记录编译字节数和剩余容量。交接包读取器先校验原包及摘要，再提供材料。[准备叶节点](../../definitions/workflows/leaf-calls.md) · [验证交接包](../../development/evidence-and-export.md)
