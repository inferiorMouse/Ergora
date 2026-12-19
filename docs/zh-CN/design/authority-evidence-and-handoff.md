# 6. 证据、权限与人工决策

[English](../../design/authority-evidence-and-handoff.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计概览](overview.md)

报告可以格式完整、每一处引用都能找到原文，却依然得出错误结论。2026 年 12 月的一次分布式训练诊断中，**28 条引用全部解析成功**，因果解释却错了。这只是单份报告的观察。换用更强的模型后，应以独立对照复测诊断，另行评估引用准确性。定位证据和证明因果之间的逻辑距离依然存在。

## M3 保护什么

M3 划分了有说服力的文字和需要授权的行为。执行者可以提出补丁，审查者可以建议接受，摘要可以指出可能的加速。宿主要核对观察由谁产生、对应哪个候选、适用哪份契约以及谁有权据此行动。

| 问题 | 能回答问题的证据 | 尚待回答的问题 |
|---|---|---|
| 引用解析成功了吗？ | [`verified_refs`](../../../src/ergora/definitions/evidence_report.py) 要求依据可用的原始证据解析出来源，且没有未解析的引用。 | 来源支持这个推断吗？ |
| 客户端收到了什么？ | 经过认证的工具审计记录已交付的范围。 | 审查者理解关键代码了吗？ |
| 审查通过了吗？ | [重新打开的回执](../../../src/ergora/autopilot/attempts/_completion.py)将审查成员和结论绑定到冻结清单。 | 候选通过了必要检查吗？ |
| 按契约衡量，收益真实吗？ | 经过认证、可比、配对且质量已核验的测量。 | 当前获准采取这项行动吗？ |

进程成功退出不会产生赞成票。自动审查判定要求必需审查集合非空。没有审查者、只有咨询性审查或缺少必需结论，都不能令 `all_reviews_approved` 成立。有效的修改请求记录了异议，答复不完整则意味着契约尚未满足。

## 保护审查者的首次判断

[实验证据](../../../src/ergora/evidence/experiments.py)按生产者区分 `host_observation`、`writer_submission` 和 `writer_commentary`。盲审在生成预览、索引和授权前过滤视图。初始审查可以查看宿主观察，以及只含不透明标识的原始提交清单。按需补读具体材料会留下审计记录，作者评论仍然隔离。这样既限制了文件名和摘要对判断的引导，也保留了调查所需的原始观察。

同样的区别也适用于操作人提交的材料。对 `measured-adoption` 审查，[准入逻辑](../../../src/ergora/autopilot/inputs/_admission.py)拒绝缺少冻结材料的请求。在 `operator_attestation` 下，SHA-256 保障提交内容的完整性，审查者可以评估方法和报告的结果。该路径当前记录 `measured_adoption_eligible=false`，仍缺少来自可信训练执行器的结果与质量回读，以及实际验收权限。给文字多加一个签名也填不上这个缺口。

[优化试验路径](../../../src/ergora/autopilot/policy/trial_custody.py)单独认证原始操作、候选和比较策略。要以收益申请晋级，候选与对照必须是不同提交，样本必须配对且未开启性能剖析，科学条件须匹配，质量须通过，清理须确认。不可比的结果不能计作已验证的无改进。清理未确认还需要对账。

## 哪些信号能中断工作

| 信号 | 如何解读 |
|---|---|
| [测试卫生检查](../../../src/ergora/review/hygiene.py) | `authority_effect="none"` 提醒审查者关注可疑改动，例如被削弱的断言。提出阻断意见前先核实行为。 |
| [`_patch_history`](../../../src/ergora/autopilot/prompts/_patch_history.py) | 纯文本提示指出修订反馈连续多轮提及、且每轮均有净增长的路径。它没有序列化的权限字段，也不能强制重写。 |
| [`host_summary.md`](../../../src/ergora/autopilot/workspace/receipts/evidence.py) | 宿主封存原始诊断字节，标记 `authority_effect="none"`。时钟或显存观察可以引导调查，不能用来填补必需的晋级证据。 |

冻结的比较规则可能有误时，执行者或审查者可以提出 `assumption_challenge`。只有与符合条件的规则、契约和候选绑定且经过认证的矛盾对照，才能触发暂缓决定。证据不足的质疑只作建议。操作人可以维持结论，也可以采用预先声明的替代容差。修订会保留原始观察，为契约生成新版本，允许在剩余预算内重评或按匹配条件重测。安全检查失败不能由此豁免。

## 人工决策如何跨越崩溃

专用检查点共用 [`decision_card`](../../../src/ergora/autopilot/state/_checkpoints.py)，其中包含绑定信息、`kind` 和 `allowed_actions`。暂停时还可能提供中止等通用操作。CLI 和控制台展示记录中的选项，由宿主校验请求。

| 卡片类型 | 专用操作 | 作用 |
|---|---|---|
| `triage_short_circuit` | `continue_specialists` | 在同一轮放行跳过的专家，同时保留原始异议。 |
| `assumption_challenge` | `amend_contract`、`reject_challenge` | 决定如何处理暂缓的候选和规则。 |

`decision_id` 绑定运行、序号、轮次、节点、阶段和卡片。中断后重放同一笔已提交的请求，可以补齐缺失事件，且不会让决策生效两次。参数冲突或卡片被替换时校验失败。自由文本中的“已批准”不具备这些绑定。

## 封存的离线交接能证明什么

[导出和检查](../../../src/ergora/autopilot/handoff.py)核验原始运行证据。[回执验证器](../../../src/ergora/autopilot/exports/_handoff_receipts.py)重新打开清单与叶节点回执，核验终态决策，检查适用的试验历史。由所有者回执背书的导出要求人工最终验收。编辑缓存报告无法制造批准。

`training-experiment` 或 `development-work` 交接通过密码学摘要绑定运行、清单、预览、验收报告和回执。离线证据验证会重新计算证据包和引用文件的哈希。应与可信的原始摘要比较。一套自洽的替换材料也可以带有自己的哈希，单靠哈希无法认证签名者。

导出和验证结果都带有 `execution_authorized: false`。接收项目决定是否授权作业或检查。发送结果不确定时，应[恢复原始操作](storage-and-identity.md)。重新导出证据无法创建新的尝试。[交接测试](../../../tests/test_autopilot_handoff.py) · [CLI 参考](../reference/cli.md)
