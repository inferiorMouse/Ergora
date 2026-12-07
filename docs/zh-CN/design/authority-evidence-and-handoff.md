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

## 哈希链 Owner Receipts 与事务外盒（Transactional Outbox）

可变的 `state.json` 适合前端看板展示，但在崩溃或篡改场景下绝不能充当唯一权威真源。Ergora 用**密码学提交链**配合**事务外盒**保护每一次关键状态跃迁：

```mermaid
sequenceDiagram
  participant Op as 操作者 / 引擎
  participant Lock as 短状态锁
  participant Chain as Owner Receipts 哈希链
  participant View as 物化 state.json 与 events.jsonl

  Op->>Lock: 获取短锁并核验 Linux 时钟域
  Op->>Chain: 写入预留步与投影 (seq N+1)
  Op->>Chain: 原子发布 head.json -> 步摘要 SHA-256
  Op->>View: 物化 state.json 并追加事件槽位
  Op->>Lock: 释放锁
  Note over Op,View: 若在 head.json 提交后崩溃，<br/>以同一 decision_id 重试会幂等修复视图<br/>并恰好补齐缺失事件一次。
```

### 哈希链回执如何保护每一次跃迁

- **未提交预留恢复（`_owner_receipts.py`）**：派发任何叶前，协调器先落盘耐久预留步，并在 `PendingReservation` 中复用单次校验过的 `history_bytes`（消除锁内重复全史重放）。若在发布 `head.json` 前崩溃，恢复路径可从哈希链严格证明该预留从未发出并安全对账，绝不重复派发。
- **事件日志撕裂行自愈（`_events.py`）**：若异常中止在 `events.jsonl` 末尾残留缺换行符的半行字节，下一次追加会在同一钉扎描述符上检测末字节并先补 `\n` 再写新行，确保前游标读回绝不丢失后续事件。
- **事务外盒幂等补写（`decide_run`）**：当操作者提交批准或修订决定（`decision_id`）时，已哈希投影内的 `decision_history` 记录有界请求身份与事件描述符（不破坏外层步 Schema）。若在 owner head 提交后物化 `state.json` 或追加事件失败，以同一 `decision_id` 重试会自动修复视图并按 `(run_id, decision_id, event_slot)` 恰好补齐缺失事件一次；而参数冲突的重试会被立即拒绝。

## 单源原件核验与结构化能力谓词

真实狗粮自测暴露了两类隐蔽架构反模式，Ergora 均从根部消除：

### 1. 安全门禁绝不轻信展示缓存

如果 `auto_accept` 直接读 `run["node_states"]` 的缓存裁决，而 `handoff` 从磁盘重验冻结原件，两道门禁就会分裂；更危险的是，如果允许仅凭持久化的 `state.json["used_custom_runner"]` 标志跳过磁盘核验，篡改一行 `state.json` 就能绕过审批门禁。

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
