# 7. 接口、零沉没成本治理与非错误型 RSI

[English](../../design/interfaces-governance-and-rsi.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计概览](overview.md)

一次成功的运行也可能很难以合理成本复现。假设 Agent 打开几十个文件才找到一个定义，接着又为宿主已经支持的格式写了个解析器。错误日志可能一片空白。值得追问的是它能发现哪些能力、哪些步骤真正有用，以及更简单的工作流能否在未见过的用例上成功。

## 为下一次工具调用设计界面

[SWE-agent 的 Agent 与计算机交互界面](https://arxiv.org/abs/2405.15793)（2024 年，软件基准）和 Anthropic 的 [Writing tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents)（2025 年，工具设计与评估）启发了一种实用的检验方法。调用者能否在剩余预算内选对操作、理解输出，并从错误中恢复？

CLI 按意图组织命令，按需显示预设的详细技能列表。`ergora run` 用于启动、检查和控制运行，`ergora review` 准备和检查审查材料，`ergora workflow` 管理定义，`ergora workflow plumbing` 提供底层组合操作，`ergora exp` 用于调查经验记录。[帮助测试](../../../tests/test_cli_hygiene.py)检查解析器和管道边界的行为。具体命令见 [CLI 参考](../reference/cli.md)。

使用 Task MCP 时，审查者可以用 `outline` 定位声明、`grep` 查找调用者，再用 `read` 读取有限的行范围。大纲过大时，工具可以提示缩小搜索范围。所有工具都在准入视图内工作。升级模型或客户端后，应在相同任务上比较成功率、找到有效证据的时间、调用失败次数和读取字节数。过短的输出也可能漏掉关键线索。

## 哪些代码值得继续维护

零沉没成本治理先问，今天移除一项实现会破坏什么？成熟库满足实际约束时，就让它接管通用工作。替代方案保护不了某项不变量时，保留能守住它的最小本地机制。

| 选择 | Ergora 保留的职责 |
|---|---|
| [用 `nh3` 处理报告片段](../../../src/ergora/definitions/evidence_report.py) | 宿主检查受众和允许的标记，掌握外层文档与内容安全策略。 |
| [用 JustHTML 处理研究材料](../../../src/ergora/improvement/research.py) | 提取可见文本、过滤隐藏节点、保留技术材料的缩进。以 `sanitize=False` 提取文本不代表获准渲染不可信 HTML。 |
| [可选用 `ast-grep` 提取大纲](../../../src/ergora/agents/mcp/resources.py) | 通过标准输入传入获准的字节，忽略项目配置并限制结果大小。Python 使用自身的 AST。词法回退可能遗漏结构。 |
| [自有 Landlock 启动器](execution-and-data-plane.md) | 绑定执行前隔离和实际配置，收集启动与进程回收确认。 |
| [有界 Myers 差异算法](../../../src/ergora/review/hygiene.py) | 让变更行与 Python 物理行号一致，包括单独出现的回车符。超出编辑距离上限时报告分析不可用。 |
| [`ERG3` 写入围栏](storage-and-identity.md) | 拒绝旧连接写入，即使连接在迁移前就已打开。 |

[包边界](../architecture/module-map.md)让替换局限在相关组件内。静态测试在模块、目录和包三个层次检查环，限制备份恢复等敏感写操作的调用者。基础包 `storage` 和 `runtime` 不向其他 Ergora 包发出导入依赖。静态检查无法授权实际写入。

Stage B 展示了如何原子化退役。过时的入口、实现、打包内容、测试和说明一起移除。移除 Temporal 时保留了已登记的候选检查和原操作恢复。移除远端记忆镜像时保留了本地记忆，迁移遇到非空退役表就会拒绝继续。即使旧接口已经消失，对留存记录的责任仍在。

## 也从成功运行中学习

非错误型递归自我改进（RSI）从[只读观察](../../../src/ergora/operations/rsi_observability.py)开始。`ergora exp telemetry` 按工作流和规模分组。完成率的分母包括待完成的运行，耗时分位数采用可用样本（含 `awaiting_acceptance` 运行已完成的执行耗时）。输入词元按提供方的 `cache_included_in_input` 语义统一归算为 `input_tokens` / `total_input_tokens`、`uncached_input_tokens`、`cached_input_tokens` 与 `cache_write_tokens`。`ergora exp audit` 展示集中出现的工具错误、各种运行状态下的权限拒绝、未观察到使用的授权、不完整回执以及依赖提供方埋点的 `compaction_events`（Pi 上报 `compaction_end`，Claude Code 上报 `system/compact_boundary`，`codex exec --json` v0.177.3 不输出 JSON 压缩事件，因此 Codex 显示 `0` 表示不可观测而非保证零压缩）。`ergora exp trajectories` 追踪单次运行，包括成功案例。三者均返回 `execution_authorized: false`。

调查轨迹时可用以下六个问题检验假设。报告将诊断留给读者。

| 观察方向 | 在原始证据中核对什么 |
|---|---|
| 上下文损失 | 提示词增长是否淹没了早已提供的约束？ |
| 错过现有工具 | 执行者是否重新实现了本可以发现并使用的能力？ |
| 协同浪费 | 多次交接或叠加补丁是否改变了决策？ |
| 迎合指标或争论升级 | 工作是否被移出评分窗口？什么证据可以解决争议？ |
| 验证缺口 | 通过的检查是否触及可能失效的硬件或消费方？ |
| 操作人和配额负担 | 哪些暂停需要判断，哪些在重复相同的恢复工作？ |

未观察到使用的授权可能属于未派发的分支，也可能是回执缺失所致。提出移除建议前，先核对派发和采集情况。[观察测试](../../../tests/test_rsi_observability.py)

## 分清四个分母

[评估账本](../../../src/ergora/improvement/eval_ledger.py)在知道结果前固定计划，独立裁定提供标签。[计量逻辑](../../../src/ergora/improvement/eval_metrics.py)区分四种总体。分母为空时不报告比率。即使遥测窗口只包含某一批次的一项记录，关联评估也会覆盖整个计划，证据不足时则标明不完整。

| 指标 | 分子 | 分母 |
|---|---|---|
| D1 · 故障放行率 | 已完成且获批的故障用例 | 生产审批审计之外所有标为有故障的用例，包括未决用例 |
| D2 · 审计漏检率 | 审计发现有故障的获批样本 | 从生产获批记录中抽取并已判明有无故障的样本 |
| D3 · 干净对照误拦率 | 在保留的对照上要求修改或捏造指控的用例 | 计划中的干净孪生对照，剔除有故障或已判无效的对照 |
| D4 · 运行完成率 | 已完成且无违规的项 | 全部计划项，包括启动失败和被阻断的工作 |

D1 从故障出发，问有多少被放行。D2 从已经放行的结果出发。例如，八项已裁决审计中发现一次漏检，另有两项未决，则观测值为 1/8，未加权的上下界为 1/10 和 3/10。未决项两种结果都有可能。D3 另报未决对照。D4 避免系统仅凭少数成功结果显得可靠，却掩盖了极低的完成率。[账本测试](../../../tests/test_eval_ledger.py)

## 采用前检验反事实

成功轨迹可以启发假设。[复盘重放](../improvement/retrospectives.md)能在固定用例上比较提议改动与现用版本。对 `template-forge`，分离式检查绑定实际产品及其依赖。[宿主比较](../../../src/ergora/improvement/template_forge_eval.py)可在用例、授权、评分器和预算固定的前提下，比较现用版、简化版和提议版。隐藏对照应置于作者权限之外。行为不合格的方案不能单靠低成本胜出。

独立审计者核对确切尝试对应的胜出产品和封存比较结果。缺少可信提供方或匹配的归档时，工作流停在 `host_check_required`。一段赞成意见无法替代证据。接入方式见 [Forge 与宿主检查](../operations/autopilot.md)。是否采用仍由人另行决定。已有运行继续使用其冻结输入。
