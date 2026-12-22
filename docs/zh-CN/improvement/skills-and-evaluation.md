# 评价并采用 Skill 候选

[English](../../improvement/skills-and-evaluation.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## Skill 候选、评价与采用

导入目录遵循 [Agent Skills](https://agentskills.io/specification) 规范：`my-skill/SKILL.md` 的 YAML frontmatter 须包含 `name: my-skill` 和 `description`；脚本、参考文档与资源随完整目录一同寻址。导入会拒绝符号链接和 `.git` 目录，上限为 500 个文件 / 10 MB。首次导入某个名称会建立显式的初始基线（baseline）；后续导入只会创建候选版本，不会替换当前活动版本。

导入会在发布和登记之前校验完整副本；针对同一项目与版本的并发或中断重试保持幂等。未登记的不完整目录树可从已核验来源恢复。如果已登记版本缺失或被篡改，导入与读取均会拒绝使用或覆盖它；请从可信备份恢复并复核证据。重新导入不会修复已登记的证据。

```bash
ergora project skill import my-project ./my-skill
ergora project skill list my-project
# 修改独立来源目录，再导入候选
ergora project skill import my-project ./my-skill --hypothesis '一个可检验的改进假设'
ergora workflow plumbing evaluation register my-project evaluation.json
ergora workflow plumbing evaluation run my-project BASELINE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation run my-project CANDIDATE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation compare my-project BASELINE_RUN_ID CANDIDATE_RUN_ID
ergora project skill adopt my-project --baseline-run BASELINE_RUN_ID --candidate-run CANDIDATE_RUN_ID --revision 1 --reason '已审阅实际证据'
ergora project skill rollback my-project my-skill BASELINE_DIGEST --revision 2 --reason '记录回退原因'
```

项目维护者需提供 `evaluation.json`，示例结构如下。请按实际任务填写数据、命令和阈值：

```json
{
  "schema_version": 1,
  "evaluator_argv": ["python3", "evaluate-skill.py"],
  "evaluator_files": ["evaluate-skill.py"],
  "timeout_seconds": 60,
  "minimum_gain": 0.05,
  "max_reported_cost": 2,
  "cases": [
    {"id":"train-1","split":"train","input":{"task":"填写构造任务"}},
    {"id":"validation-1","split":"validation","input":{"task":"填写迭代评价任务"}},
    {"id":"holdout-1","split":"holdout","input":{"task":"填写独立保留任务"}}
  ]
}
```

请为 `train`、`validation` 和 `holdout` 分别登记独立用例。相同的 JSON 输入不能出现在不同划分（split）中，即便使用不同 ID、重排键顺序，或使用等价数值表示（例如 `1` 与 `1.0`）也不允许。对于源自同一原始运行或示例的相关输入，请赋予相同的可选 `lineage` 标签，并将这些用例放在同一划分中。维护者仍需自行负责来源独立性与暴露记录。已保存的跨划分重叠套件和运行仍可读取用于诊断，但采用 Skill 必须使用严格互斥的划分套件。

可信评价器从标准输入读取 `{"skill_dir":"版本目录","case":具体input,"budget":{...}}`，在独立工作目录中运行，并在退出码为 0 时向标准输出返回单个 JSON 对象。带分数的响应形如 `{"score":0.8,"passed":true,"cost":0.01,"feedback":"具体执行反馈"}`。`score` 必须在 0–1 之间，`cost` 必须为非负有限数。`passed` 表示项目的实际正确性检查，候选自身不能自证通过。经实测错误的回答可以得 0 分且 `passed: false`。

如果评价器已完成自身工作与清理但无法给出分数，可返回 `{"outcome":"unevaluable","cost":0.01,"feedback":"无法对回答评分"}`。当套件固定了执行身份时，响应还可包含 `execution_identity`。已知成本时填写非负有限数，未知时填写 `null`。用例记录将 `outcome` 与原进程 `status` 和 `returncode` 分开保存。此时该次运行会以 `failed` 终止，若上报成本越过上限则以 `budget_exhausted` 终止；它不会向比较/采用门禁提供任何分数。启动失败、非零退出、超时以及非法标准输出均不构成可信报告。

对于由模型驱动的对比，套件可通过 `execution_identity` 固定 `provider`、`model` 与 `cost_unit`。可信评价器须根据其实际观察到的执行与计费情况返回相同字段。缺失或不一致的身份会立即停止该次运行并扣留评分。用例记录保留实际观察到的身份与合法的上报成本；仅当报告使用套件规定的计费单位时，汇总统计才会纳入该成本。配对比较会在每个成功用例上检查固定身份。供应商账单与模型身份仍取决于可信评价器提供的底层证据。

标准错误可用于输出诊断信息。`evaluator_files` 声明需要固定的评分源码和依赖文件，其 SHA 与解释器 SHA 都会被记录。其他运行环境、数据以及导入依赖仍需由维护者自行固定并复验。

`budget` 暴露当前用例生效的各项限制：

| 字段 | 含义 |
|---|---|
| `deadline_monotonic` | 同一宿主机上的绝对 `time.monotonic()` 截止时刻：取当前用例套件超时与原搜索截止时刻中的较早者。 |
| `remaining_seconds` | 组装请求时的剩余秒数；环境准备与输入投递会消耗这一快照。请使用绝对截止时刻，避免变相续期。 |
| `remaining_reported_cost` | 扣除已完成结果后的套件/搜索上报成本余额。成本在调用完成后到达，因此可能会超过该余额。 |
| `remaining_batch_calls` | 当前评价批次中本用例及后续可用的用例槽位数（含当前用例）。每次用例分派调用一次评价器。 |
| `unreserved_metric_calls` | 独立评价时为 `null`。 |

进程所有者会在写入输入和完成准备之后、启动命令之前检查截止时刻，并在等待期间沿用同一截止时刻。在 Windows 上，受控子进程也会收到这一截止时刻，并在读完并编码全部输入之后、命令准入之前立即复查。配合运行的评价器必须在该截止时刻内为评分和自身确认清理预留时间。单调截止时刻是本地进程协调值，不是可移植时间戳，也不是可续期的恢复预算。这些用例计数器既不统计也不授权嵌套的供应商/模型调用或重试；任何独立授权的有限内部调用均由可信评价器自行负责。普通的进程组清理无法证明启动了独立进程组的评价器已完成清理；嵌套的受监管执行必须保留其原有的停止/回收所有者。超时、中断与缺失结果绝不授权替代调用。

评价套件会固定评价用例、命令、阈值与文件身份；`argv` 中已存在的文件也会自动计算指纹，以避免未声明的评分入口。内置 Python 评分模块采用跨版本规范可执行 AST 指纹（`_scorer_fingerprint.py`，对注释、文档字符串与格式排版保持不变，同时对任意可执行语义变更保持敏感）。修改评分逻辑后，须登记新套件并对基线与候选双方重新运行。候选目录内容与可执行权限位在评价前、评价后、比较时以及采用时均会接受身份核验。采用要求双方均完成完整评价、候选通过正确性检查、验证集达到 `minimum_gain`、保留集无回退，且匹配当前的活动基线与修订版本。仅含部分 `train` / `validation` 的搜索记录不能替代完整评价。采用前可以核对最终 `holdout`；但反复查看并针对其调优会污染独立性，因此维护者应定期刷新保留集用例。

完整套件运行会在 `suite.json` 中归档冻结的清单。子集运行会按登记顺序归档所选用例，并在快照中标记 `partial: true` 以及完整的已登记 `suite_digest`。快照记录批次输入；提前终止可能导致部分已选用例未进入执行。运行记录会列出实际尝试过的用例及其结果。

比较与采用会读取完整套件快照以及每个已完成用例保存的评价器请求与响应，逐项核对顺序、划分、Skill、用例输入、分数、正确性与成本。同一批次使用统一的请求格式：带预算的请求必须携带原始成本余额，早于预算信封格式的旧批次则沿用其记录的批次上限。当前运行会以 SHA-256 绑定精确的请求和响应字节。如果某次已完成评价的证据不一致，比较操作会扣留采用资格、将该评价排除在成本小计之外并报告覆盖不完整；其保存的记录仍可通过 `ergora workflow plumbing evaluation show` 查看。复核绝不会再次调用评价器。

成本来自工具上报。当每个已进入执行的操作都上报了已知成本且总和可表示时，`reported_cost_complete` 为 `true`。带有已知成本的合法 `unevaluable` 结果会全额计入。显式的 `null` 会让 `reported_cost` 停留在已接受的小计并将完整性置为 `false`。缺少该字段的历史记录保留原始数据，其完整性为未记录。比较与采用保持原有的质量门禁。

原始记录在进入评价器之前即标记为未完成，每笔已接受的完整成本在继续下一步工作前都会先持久化。未知上报会中止后续调用；中断不会授权替代调用或重置时钟。超出上报成本预算时会保留完整的超支数额并停止后续调用。完整的上报覆盖率不能认证实际的供应商账单、内部用量、模型身份或硬性费用上限；请结合供应商配额共同控制实际开销。进程输出、失败记录与输入保存在私有运行目录中；删除记忆不会追溯改写已归档的任务输入或独立备份。

### 检查评测套件独立性

公开评测套件用 `evaluation.validate_disjoint_cases` 检查训练集、验证集和留出集的仓库、谱系和用例输入是否独立。操作者管理的优化托管通过 `ergora exp verify`、`adopt` 与 `revert` 执行。

### 真实仓库预设评测协议

合成 `pairs` 对照可快速捕获提示词回退，但验收内置或新锻造的工作流模板，还需要面向真实仓库的评测协议与极简基线挑战者（在相同模型、推理档位、权限、冻结输入与总预算下的单一干净上下文 Agent）。执行与盲评打分都应在全新上下文会话中进行，仅接收基线前冻结快照、原始基线证据与通用评分细则——严禁暴露后续提交、事后报告或派生经验笔记。由于 `replay_graph()` 要求同时包含生产者与独立必需审查者，纯单 Agent 挑战者须与其余对照臂共同接受同一外部盲评器评分，并统一计入所有审查者或可选辅助调用的成本与耗时；同时锁死单 Agent 臂的权限对等（相同只读权限、相同冻结仓库视图、禁止隐式派生子 Agent）。依据简洁平局决胜规则，若更简拓扑以更低成本或更短耗时取得同等质量，优先采用更简形态。

| 预设族 | 真实仓库冻结输入 | 核心评分维度与对照臂 |
|---|---|---|
| `engineering-review` | 含跨文件与守卫缺陷的历史 PR、干净对照组以及同一冻结仓库视图下的大型多文件 PR | 分别统计**唯一关键缺陷召回率**、**干净对照误报率**与**跨叶重复率**；对比完整多叶、精简全视角透镜与单 Agent 挑战者。 |
| `training-optimization-loop` | 真实训练仓库优化前的历史时间回溯快照与基线 trace（屏蔽后续提交与报告） | 将内置的 `execute` → `review` 工作流与单 Agent 挑战者对比。将冻结任务包、仓库视图和原始 trace 直接交给执行者。设置 `review_stage: proposal-readiness`，盲评首轮实验提案的合法性、目标可达性、可证伪性与决策价值。吞吐或 MFU 结论须由独立同口径 GPU 实跑验证。 |
| `ergora-training-flow-map` | 多模块真实训练仓库的冻结提交 | 对比单 Agent 挑战者，核查文件/符号准确度、真实运行时路径解析以及零臆造调用链。 |
| `evidence-report` | 杂乱的真实遥测数据包，外加 1 个冻结诊断模式用例（`--leaf-skill root/author=ergora-root-cause-diagnosis`） | 对比单 Agent 挑战者，核查来源忠实度、拒绝在无证伪探针时背书未测修复以及确定性报告契约。 |
| `ergora-optimization-report` | 包含混合改动、`exploratory` 采样计时与失败分支的多轮优化日志 | 对比单 Agent 挑战者，核查归因诚实度（组合与单点、无采样与有采样分离）及失败/噪声记录保留度。 |
| `template-forge` | 真实历史模板缺陷以及纯减法 / `no-change` 对照用例 | 核查减法优先倾向、审计叶对植入缺陷的召回且不误拦干净最小补丁，以及下游回放有效性。 |

通用方法保留在通用 Skill 中，仓库或硬件特定的实战策略当前通过操作者筛选的 `--evidence-file` 或显式挂载的带版本案例笔记传入（Autopilot 自动经验召回目前要求精确匹配项目、`repo_identity`、提交与工作流版本，且仅召回已核验的原子经验正文，普通带版本案例笔记不会跨提交自动召回）。若简化后仍存在无法解释的顽固失手，操作者可委托发起 1 份有界外部调研单：从具体失败决策出发，在隔离步骤中挑选一手资料 URL 并用 `ergora project research` 钉死快照，将原始网页隔离在高权限作者与打分器上下文之外，明确记录负向证据与适用边界，最后向独立的回放与采用所有者提交最多 1 项可证伪改动（包括删除）。

### 启用或停用当前 Skill

用 `ergora project skill list my-project` 查看当前摘要、修订号和 `active` 标志。每次启停都会推进该 Skill 的修订号，摘要保持不变。每次操作都使用刚读到的修订号。

```bash
ergora project skill deactivate my-project my-skill --expected-revision CURRENT_REVISION --reason "暂停自动选择"
ergora project skill list my-project
ergora project skill activate my-project my-skill --expected-revision NEW_REVISION --reason "恢复选择"
```

启停影响[自动选择](../operations/autopilot.md)资格。仅限手动选择的 Skill 仍需显式指定。更换版本请使用采用或回退。已冻结输入保留原有身份。

### 在后续工具调用中使用

```bash
ergora workflow plumbing agent run my-project implementer --prompt task.md --skill my-skill --recall '相关项目约定'
ergora project skill export my-project ADOPTED_DIGEST ./export/my-skill
```

`--skill` 读取该名称当前已采用的完整版本；`--recall` 使用当前项目的记忆后端。运行记录会保存实际的 Skill 摘要、记忆修订版本与 prompt 摘要；归档输入可用于核对其实际消费情况。回退后，下一次调用将读取恢复后的活动版本。导出会选择一个同名的新目录，不会覆盖现有项目文件；维护者可按宿主约定将其安装到项目的 `.agents/skills/` 目录。这些操作既不改变在途 Autopilot 运行，也不修改全局宿主配置。

继续阅读：[将复盘成果带入下一次任务](workflow.md) · [工作流组合](../definitions/workflows/compose.md)。
