# 权威性、证据链与崩溃恢复

[English](../../design/authority-evidence-and-handoff.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计哲学与第一性原理](overview.md)

自治工程系统里最危险的缺陷往往藏在边界处：零审查叶运行时系统竟宣称“全部审查通过”、进程恰好在提交决定与追加事件日志之间崩溃、修改展示投影文件就绕过了审批门禁，或者单个审查叶误把父工作流的全局描述当成自己职责而尝试拉起兄弟审查员。

Ergora 把权威性校验与崩溃恢复当作一等公民状态机不变量来设计，而不是事后打补丁。

## 为什么“干完活”绝不等于“已验收”

在 Ergora 中，执行结束（`status = completed`）与获得变更或晋升授权是完全分离的事实。贯穿 [ADR 0001](../architecture/decisions/0001-refactoring-foundations.md) 与 [ADR 0010](../architecture/decisions/0010-durable-campaign-orchestration-and-task-acceptance.md)，Ergora 严格执行**事实分离**：

- **五重能力诚实报告**：组件声明、包是否安装、后端认证、服务连通与任务验收彼此独立汇报——在 `components.json` 中写一条元数据绝不会凭空造出未实现的能力。
- **四事实任务验收（`task-acceptance-contract.json`）**：执行状态、验收裁决、命名后继认领（原子预留防重复续跑）与属主核验的资源释放是四件相互独立的事实。
- **默认不授权执行**：Autopilot 导出的交接包永远标记 `execution_authorized: false`。只读规划或优化提案绝不会静默触发 GPU 训练或向代码库推送提交。
- **三档证据信任边界**：
  1. **零冻结材料**：默认阻断（fail-closed），任何审查者不得批准缺失或无法核验的结论；
  2. **操作者证明（`--evidence-file`）**：SHA-256 仅证明操作者提交文件的字节完整（`evidence_trust_level: "operator_attestation"`），可用于 `proposal-readiness` 提案准入，但**绝不能**单独放行 `measured-adoption` 实测采纳；
  3. **可信实测采纳**：必须满足原候选身份、可信执行器/质量回执与显式验收权三方机检匹配。
- **必审集合非空**：自动验收严格校验 `bool(required_reviews) and all(verdict == "approve")`。零审查叶或仅含 `advisory` 审查叶的工作流永远无法满足 `all_reviews_approved`——从根本上消灭 Python 的 `all([]) == True` 空集合陷阱与纯建议审查绕过。

## 运行状态与所有者回执

SQLite 保存运行状态、准入时冻结的绑定与超时策略、所有者回执和有序事件。每次修改运行记录都须匹配原 `fencing_epoch`。提交后才向调用方发送进度。文件系统保存冻结的输入与证据。

```mermaid
sequenceDiagram
  participant C as 协调器
  participant DB as SQLite WAL
  participant A as 执行器
  C->>DB: 提交原始尝试、输入标识与截止时间
  C->>DB: 核对版本并提交派发授权和事件
  DB-->>C: 提交成功
  C->>A: 使用原始尝试启动
  A-->>C: 返回结果与证据
  C->>DB: 核对版本并记录结果
```

### 中断后如何恢复

启用所有者回执时，准备完成且尚未授权的尝试可以在原时钟域内恢复。协调器检查原始输入、剩余时间和本地执行记录。授权后中断则先核对已记录尝试的结果与清理状态。手动验收必须覆盖全部选定叶节点的原始预留。

操作决策按 `decision_id` 保存。重试相同请求时，按 `event_slot` 补齐缺失的事件。重复请求不会再次消费决策，参数冲突会被拒绝。

## 单源原件核验与结构化能力谓词

真实狗粮自测暴露了两类隐蔽架构反模式，Ergora 均从根部消除：

### 1. 安全门禁绝不轻信展示缓存

自动验收与交接检查均须核验原始回执。运行记录中的缓存裁决和自定义执行器标志无法单独证明验收通过。

Ergora 抽取了**唯一的无环底层原件核验器**，位于 `_checkpoints` 与 `handoff` 下游供两者共用：

- 入口处即校验完整审查叶集合与唯一叶路径（`bind_frozen_review_requirements` 与 `extract_leaves` 同步拦截缺失、多余或重复叶路径）；
- 对全部真实持久化运行，始终直接重读并校验磁盘上的冻结输入、输出 SHA-256 摘要与裁决；
- 单元测试的内存 `leaf_runner` 回调只能经进程内可信调用上下文显式注入，绝不信任持久化标志，且永不可签发 `owner-backed` 交接包。

### 2. 用结构化能力谓词替代硬编码白名单

在 `--owner-receipts` 中写死 `if preset == "training-optimization"`，会在第二个合规工作流（如 `engineering-review`）需要属主回执时立刻失灵；而把写死 1 个改成写死 2 个只是拖延问题。

Ergora 改为基于冻结清单与运行契约的**结构化能力谓词**进行准入：

- 冻结的确定性只读 DAG；
- 原生执行器与已核验的 Linux 时钟域；
- 显式声明 `final_accept = {mode: "human", when: "after"}` 人工终态门禁；
- 导出时选择 `training-experiment` 或 `development-work` 交接类型，均记录 `execution_authorized: false`。

同时，存储准入诊断（`admission_clock`）仅输出稳定错误码、固定逻辑位置标签（`home`、`autopilot`、`autopilot/runs`、`ancestor`、`clock`）与可操作修复建议（如 `chmod 700`），严禁泄露宿主机绝对路径、真实 UID 或 procfs 标识。

## 叶节点作用域与回执

多叶图运行在准备好的提示词中标明所选节点及其职责。冻结的渲染策略决定准入与分派使用的确切字节。每次尝试各有资源测量记录。恢复时，操作者可以先比较原始提示词和结果，再复用证据。[渲染策略](composition-and-definitions.md)
