# 生成来源绑定的复盘候选

[English](../../improvement/retrospectives.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 运行边界上的本地经验

启动时，自动驾驶按所选项目、提交和适用工作流检索本地有效的经验版本。系统冻结最多三个匹配句柄、整包摘要以及带有 `historical-advisory` 标题的文本。4,096 字节上限仅计入渲染文本的 UTF-8 字节。每个叶节点接收工作流通用卡片和匹配其准入后端的卡片。编译后的提示空间不足时可省略这些建议。无匹配时不向提示添加文字。检索不进行远端同步，重新打开运行时使用冻结的选择。

在配置中设置 `distill_lessons: true`，系统会在完成或失败状态提交并释放运行锁后检查证据。对已有运行，可执行 `ergora run distill RUN_ID` 请求检查。经验证的约束反例、严格验证的最优候选改进，以及与原始尝试匹配的失败可生成一张本地经验卡。证据不合格或重复时返回 `no-new-lesson`，不调用模型或新增卡片。对含义不明确的进程退出，须通过命令行 `--backend` 或 SDK 显式启用综合判断。SDK 调用方可同时提供计量回调与所有者剩余的观察预算，请求综合判断。共享经验卡仍须单独决定是否发布。

工作流可以在未配置 `acceptance_command` 的情况下完成。生成 `verified_resolution` 时，唯一的写入节点必须提交实际变更，工作区保持干净，证据采集完整。主机必须在沙箱中针对该提交执行准入命令，命令须通过且未改变工作区。所有必需审查均须批准，其中至少一项来自独立的下游审查者。人工批准和写入节点的日志都不能替代这两项检查。主机验收通过后无需另交日志。验证范围仅限命令实际检查的内容。

观察器优先采用基准结果和工作区反例。修复卡将上游诊断或写入节点摘要与审查摘要配对，展示完整的基线和候选提交标识，在 `repo_scope.commit` 中保留基线，并引用原始审查结果及其摘要值。`resolution_proof` 绑定 `head_commit`、`workspace_artifact_uri`、`workspace_artifact_sha256`、`acceptance_command_sha256` 和 `review_attempt`。更正卡片时保留这些绑定。本地和共享召回都排除缺少证明的卡片。工作区反例单独保留 `review_sha256`。已冻结的提示保持不变。

所有 `no-new-lesson` 响应都包含限定取值的 `reason`。例如，已核验但未配置主机验收的运行会返回 `{"status":"no-new-lesson","reason":"host-acceptance-not-configured"}`。

| 检查对象 | 可能的原因 |
|---|---|
| 运行状态、原始回执和计量 | `unsettled`、`snapshot-drift`、`insufficient-evidence`、`missing-metering` |
| 已提交的变更与批准 | `no-change`、`review-not-approved`、`host-acceptance-not-configured`、`host-acceptance-failed` |
| 筛选和存储 | `no-eligible-signal`、`duplicate`、`expired` |
| 可选的计量综合判断 | `synthesis-required`、`synthesis-unconfirmed` |

证据采集不完整时，观察器返回 `incomplete-evidence`，提炼结果将其归入 `insufficient-evidence`。

## 观察已完成的运行并验证工作流提案

选择已结算的自动驾驶运行、已安装的根工作流包摘要以及固定的 `workflow-replay` 套件。指定能计量用量的 HTTPS 推理端点，以及可使用的原运行耗时和提供方词元份额。两项份额均须大于零且不超过一。观察与所有回放共用这份额度。观察器只读原始回执、提示词、资源与用量，可以在同一份 `edits` 提案中修改多处已授权的指令或 Skill 文本、增删声明的可选节点，或一起修改节点拓扑与输出绑定。宿主重新编译并核对授权、独立审查与受保护的行为。

观察器核验每次提供方调用的密封遥测回执，包括重试。回执缺失或不一致时无法观察。无法获取的令牌数保持未知。验证时遥测摘要必须与原始记录完全一致。

[自动驾驶观察器](../../../src/ergora/autopilot/coordination/observer_input.py)提供原始运行冻结的 `leaf_projections`。观察时在推理前验证该策略，并保留它用于回放。

```bash
ergora workflow plumbing retrospective observe PROJECT --run RUN_ID --snapshot ROOT_DIGEST --suite suite.json --endpoint https://inference.example/observe --wall-share 0.1 --cost-share 0.1
ergora workflow plumbing retrospective verify PROJECT --proposal PROPOSAL_DIGEST --suite suite.json --expected-best ROOT_DIGEST
```

将返回的 `proposal` 摘要传给 `verify`。可通过 `--expected-best` 指定当前最优版本的摘要。省略时，选定版本仍须与提案的原始快照一致。验证器以相同的训练、验证和留出用例运行基线图与候选图，分别校验清单。若包含基准作业，须在每个用例的 `tool_receipts` 中将编译后的工具路径绑定到原尝试标识，并保留请求端口和值。两个图读取相同的已核验输出，回放期间不启动作业。回执缺失、来自其他作业或受保护的工具请求有变更时，回放会被拒绝。

晋升要求选定版本通过必需输出、审批和受保护行为检查，并满足开销限制。仅追加的 `observer-results.jsonl` 记录裁决、回放引用、差值及选定摘要。当前最优版本已变化或证据不完整时，结果为 `no-change`。普通工作流晋升会发布新的不可变版本。对于运行专用的专家基准流程，获胜清单归档供回放。实际执行须重新授权。[自动驾驶](../operations/autopilot.md)

要读取已结算的验证结果，请使用相同的提案摘要和套件字节，并沿用首次验证时的 `--expected-best` 参数（包括省略该参数）。重试参数冲突时，命令以错误状态退出，账本内容保持不变。请将 `trial/promotion.json` 与试验归档一同保留。恢复和后续观察核验原始选择、评估器和判定逻辑的原始摘要、清单、测量及嵌套归档，不会重新评分。新认证和显式离线评分要求评估器和判定逻辑的摘要与当前代码一致。

## 评估故障用例与有效对照

在固定的工作流回放套件中添加 `pairs`。每项依次列出故障用例与有效对照的标识，例如 `["shape-fault", "shape-control"]`。每个用例恰好出现一次，每个分组至少有一对。同一对用例使用不同的实际工作流输入，且属于同一仓库和谱系。训练、验证与留出分组之间的仓库、谱系和实际输入均须互不重叠。

每个用例的 `quality` 映射都只填写同一个输出端口。工作流有产出代理时，使用该代理的结果端口。例如，故障用例的 `quality.answer.summary` 设为 `intervene`，有效对照设为 `preserve`。纯审查工作流须直接或经汇合节点导出实际审查结果。用 `review_fault` 和 `review_clean` 核对已裁定的缺陷。即使经过嵌套工作流，评分器也会依据原始叶节点的契约解释每份回复。

动作须与记录的裁决一致。批准不能算作干预。仅检查空对象或被忽略的说明文字无法证明目标达成。报告列出命中、漏报、误报和正确对照。在有效输入上要求干预计为误报。动作正确但证据有误仍算该用例失败。

固定 `model_revision`、`reasoning_mode` 和 `effort`。计量回放服务须在返回 `response` 和 `tokens` 时确认这三项。每个叶节点编译后提示词的 UTF-8 字节上限取原始授权与套件 `max_prompt_bytes`（默认 16,384）中的较小值。在公开留出输入前固定 `editable_text` 和 `optional_nodes`。

当前最优版本、候选、简化版本和计划内的删减版本都必须在每次测量中对每个目标至少成功一次。即使所有有效对照都通过，故障命中为零的版本也没有晋升资格。报告仍保留实测开销。删减试验能表明更小的方案有效，但只有单独预留的候选或简化版本才能发布。

质量相当时，至少一项实测开销须下降，其他开销的增加须在容差内。仅凭延迟作出裁决时，须在同一剩余额度内复测两个版本。

优化评估时，宿主从独立于评分器输出的可信执行记录提供 `HostRunner.execution_receipts` 或 `WorkspaceRunner.execution_receipts`。键为原始作业的 `execution_id`。值为包含 `execution_id`、`subject_sha256`、`input_digest`、`hardware`、`workload`、`baseline` 和 `candidate` 的规范 JSON 对象的 SHA-256。Forge 使用计划中的 `arm_sha256` 和输入摘要。前者覆盖暂存版本的完整绑定，包括运行和激活配置。工作区回放使用实测工作区摘要和 `case_input_sha256(case["input"])`。每对测量都须有唯一的 `measurement_id`，并在所有用例、复测和版本之间对应不同的已认证执行。测量数值可以相同。

从裁决的 `ablation` 字段读取归档路径（相对于账本目录）及其 SHA-256，保留完整试验目录和原始套件。以下命令在本地重新评分，不调用模型、不运行作业，也不写入账本。

```bash
ergora workflow plumbing retrospective ablate --suite suite.json --archive trial/ablation.json --archive-sha256 INDEX_SHA256
```

比较完整但未通过晋升时，仍可读取报告。摘要不符、回执缺失或采集不完整时，命令返回非零退出状态。

## 为单个项目文档提出更正提案

当一次行为纠正应当沉淀为持久的项目规则或经验教训时，使用此显式路径。在已登记项目仓库中选择一个现有 Markdown 文件（例如 `AGENTS.md`）。已经由开发任务授权的常规文档修改沿用该任务合同；导入的聊天文本仅作报告来源材料。符合条件的普通[项目原生会话](../reference/cli.md#项目原生会话)也可在其当前轮次内建议具体改动（项目可选择退出），但后续仍须经过相同的精确操作员应用门禁。

冻结自定义只读作者的完整清单。示例使用 `root/propose`，请按实际清单选择实例。作者须按 `prepare-document` 提供的响应合同返回 JSON。

```bash
ergora workflow plumbing retrospective prepare-document my-project --document AGENTS.md --correction ./correction.txt --source "Explicit operator correction" --revision PROJECT_REVISION --manifest ./correction-manifest --instance root/propose --directory ./correction-input --max-prompt-bytes 500000
ergora workflow plumbing run-input my-project ./correction-input --mode text-only --timeout 240
```

`correction.txt` 包含完整的 UTF-8 更正说明。准备阶段冻结其原始字节、当前文档全文及上位治理规则、仓库/HEAD、项目修订与原控制权威；未提交的文档内容作为变更前镜像保留。`--max-material-bytes` 约束更正、文档、规则字节与替换全文，完整 prompt 另受单独上限约束。超限、非文本、符号链接或项目外目标均直接失败而不截断。模型调用由独立的 `run-input` 显式发起，后端不支持时显式失败。一次性或缺少依据的更正可返回 `candidate: null` 而不修改文档。

使用原输入摘要与调用回执中的结果路径/SHA 生成完整的宿主机预览：

```bash
ergora workflow plumbing retrospective preview-document my-project ./correction-input ORIGINAL_RESULT --revision PROJECT_REVISION --input-digest INPUT_DIGEST --result-sha256 RESULT_SHA > ./document-preview.json
```

阅读 `change.before`、`change.after`、`change.diff` 以及经验教训、适用性与 `scope`，其中包含完整原文/替换文与精确文件身份（含原始换行符、BOM、尾换行状态与文件权限模式）。`check-document INPUT RESULT --input-digest DIGEST --result-sha256 SHA` 可离线执行相同检查，但仅在原控制目录执行的 `preview-document` 才封存可执行候选。两个命令均不修改项目文档，也不构成同意；候选或来源文本中声称用户已同意并不构成同意。

已完成且符合条件的原生会话响应会直接以 `correction_suggestion.preview` 提供该完整对象，无需第二次模型调用或单独生成确认；使用下方命令时请保存该 preview 对象本身而非整条 Agent 记录。其原生请求/结果身份仍作为真实原生来源保留，并非组合结果或交接包。普通状态读取仅携带不可变候选引用，控制台按所选候选单次拉取渲染完整正文，并独立刷新当前动作状态。缺失、不受支持或格式错误的建议不会触发任何自动后续调用。

审阅精确预览后，使用其 `candidate_digest`、`change.before.sha256` 与 `scope_sha256` 提交单独的显式决定：

```bash
ergora workflow plumbing retrospective apply-document my-project ./document-preview.json --revision PROJECT_REVISION --candidate-digest CANDIDATE_DIGEST --base-sha256 BASE_SHA --scope-sha256 SCOPE_SHA --confirm
ergora workflow plumbing retrospective document-status my-project ./document-preview.json
```

应用操作支持本地 Linux/WSL 上具备同步与替换支持的普通文件；预览与状态会报告实际可用性。这是显式的同用户操作员边界，既不是受保护人类身份认证，也不是操作系统隔离。协作中的 Ergora 写者共享仓库互斥锁；忽略该锁的外部编辑器可能与文件系统替换产生竞态，应用期间应暂停外部编辑。

宿主机在替换前即刻复核原输入/结果字节、项目修订、仓库/HEAD、上位规则、路径/inode/mode 及变更前字节。任何漂移都会拒绝旧候选：须基于当前内容重新准备、审阅完整新 diff 并确认新身份。拒绝或撤回尚未尝试的候选：

```bash
ergora workflow plumbing retrospective withdraw-document my-project ./document-preview.json --reason "不沉淀此条经验"
```

如需编辑或取代既有提案，使用 `--parent-preview ./document-preview.json` 重新准备、保留其原结果与权威引用，再获取并审阅完整新替换内容。最终应用时会在锁内再次核验直接父提案的原结果与历史；父提案变更须重新准备、预览并确认，显式呈现为未决的父提案保持未知。旧候选的接受决定永不复制。保存记忆、采用活动 Skill 与代码变更仍为彼此独立的动作。

请保留完整原输入目录、结果、预览与控制目录。预览绑定宿主机签发的原槽位以及控制根/数据库身份：其他 `--home`、复制/缺失槽位或恢复后的替代权威均无法消费它。备份与历史检查保留既有行为，不支持迁移旧预览消费；请在原控制目录下重新查询状态。状态将原回执与当前文件观察分开报告。缺少充分回执的已消费或中断尝试保持 `unknown`，查询状态或重复 apply 均不会重发；应保留其原记录与已捕获的暂存文件证据，新取代提案须展示该未决历史并取得自身精确决定。

原槽位在发出决定前保存持久的消费记录。丢失签发记录会得到未知/不可用历史，而非恢复就绪；不能从已保存预览重建缺失的消费记录。在同一权威下手工用早期快照替换全部日志文件超出协作边界，不受支持；须遵循完整备份与恢复合同，恢复后的身份不能消费旧预览。

## 完整选择离线证据用于复盘

基础安装无需控制数据库或在线服务即可读取原完整索引：

```bash
ergora workflow plumbing handoff read ./task-handoff.zip --sha256 EXPECTED_PACKET_SHA256
```

先在 `index.jobs` 中核对原 `job_id`、回执与产物 `name`，再将显式选择保存为 JSON 文件，例如：

```json
[{"job_id":"JOB_ID","name":"ARTIFACT_NAME"}]
```

```bash
ergora workflow plumbing handoff read ./task-handoff.zip --selection ./selection.json --sha256 EXPECTED_PACKET_SHA256 > ./retrospective-evidence.json
```

最多选择 32 项。每项返回完整 UTF-8 正文、原作业/回执/产物身份及字节数，并保留完整原索引、包/manifest/索引摘要以及原失败、取消与未知成本；不同作业的同名产物需分别选择。省略 selection 仅读取索引而不预取正文。完整包仍先核验，正文直接取自同一份已核验字节，不重开源路径、不解压也不执行 ZIP。非文本、NUL、缺失/重复选择或最终规范 JSON 超过 1 MiB 均显式拒绝，绝不截断或返回部分成功；常规缩进 CLI 输出可能更大，完整 Agent 输入仍受原容量准入约束。

输出为版本 1 纯 JSON（类型 `ergora-handoff-selection`），`sha256` 对其余字段按排序键、无多余空格的规范 UTF-8 JSON 计算，可作为原 `ergora workflow plumbing prepare --task` 的显式材料输入。原 `execution_success: null`、`origin_authenticated: false` 与包校验范围保持不变。该操作不更新记忆或活动 Skill；复盘提案、独立评价与显式采用属于后续操作。

在控制台选择“复盘改进”，输入控制台机器上的交接包路径及下载时核对的整包 SHA，点击“读取交接包目录”。其项目 ID 须与当前项目一致，默认不勾选；按原作业/材料名选择后点击“读取选中完整材料”，展示全部原文、来源与选择身份，并可下载 CLI 兼容的 `selected-artifacts.json` 与完整 `retrospective-evidence.json`（后者内部 `sha256` 为上述规范身份，区别于 JSON 文件字节摘要）。更换来源或重读目录使旧选择失效；重读成功清空勾选，失败保留输入与失败状态。原所有者拒绝二进制、NUL 与超容量结果，无法通过分页或截断绕过。候选准备、只读模型调用与结果导出均须显式提交，随后单独进行[可信评价与显式采用](skills-and-evaluation.md)。

## 在页面准备完整复盘输入

仅在“复盘改进”中读取选中完整材料后，“准备复盘候选输入”表单才会启用。选择 Skill、项目记忆或工作流方向：Skill 需“读取当前基线”并显式选择活动头；记忆需显式选择有效修订或“新建记忆”；工作流另需输入待改进的完整目标 manifest、摘要及目标根的新版本（它与候选作者的 manifest 是两个独立输入）。

填写改进目标、已保存的作者完整 manifest 路径、作者实例、新输入目录与完整 prompt 字节上限，再点击“保存完整候选输入”。所需三个 preset 与作者 manifest 见下文各方向说明。服务端重新校验基线、证据与完整权限/资源/容量，不覆盖已有目录。保存成功仅产出完整原输入；显式调用、检查与导出通过本页独立操作完成，[可信评价与采用](skills-and-evaluation.md)仍为独立步骤。

若准备失败、回复丢失或页面切换，保留原提交目录并在“复读已保存输入”中显式读取该路径：该操作核对完整原输入/请求/继承材料与所属项目，不按新表单重建也不自动重准备。来源头或记忆日后失效不会改写已存输入，新准备则使用当前有效来源。迁移至另一台机器须携带整个输入目录，而非仅保存页面返回的 JSON。原 `ergora workflow plumbing verify-input INPUT_DIRECTORY --material` 可离线核验完整目录，实际 `run-input` 会重新执行当前后端准入。

## 在页面显式调用冻结的只读叶

“工具绑定”与“复盘改进”均提供“调用冻结的只读叶”。填写控制台机器上的完整输入目录与原摘要，选择冻结定义请求的后端或显式指定后端/模型/原因及可选 Codex 推理配置路径，点击“检查当前只读准入”。页面展示原角色、请求与实际后端、全部材料身份及权限上限；该检查仅为当前观察，实际调用前会再次校验，修改输入或后端须重新检查。

确认后填写超时时间并显式提交单次调用。执行期间字段锁定，页面不会自动重发或续接。关闭窗口、切换页面或网络错误不代表原调用停止；重新打开窗口并显式点击“读取原调用记录”，按输入摘要、后端与开始时间核对最近 100 条原记录。结果状态即为原运行状态：HTTP 成功响应仍可能记录了 `failed`/`timed_out`。读取完整结果请看结果文件与 SHA，诊断信息为有界展示。

从“复盘改进”打开时，成功的原记录支持“带入原结果检查”，自动复制保存的运行快照目录、输入摘要、结果路径与 SHA；核对方向后显式检查与导出。后续审查者输入须依据下方完整检查 JSON 另行准备，不会自动传递。对于无模型下限的自定义定义，作者与审查者优先选择不同后端并在回退时记录原因；内置叶保留声明的下限。此入口仅支持 `text-only` 只读叶，工具限制不提供操作系统隔离，也不授权正式任务、评价或采用。通用输入的任务正文不含统一项目字段，所选项目即本次运行的归属；复盘检查会独立核对其原项目声明。

## 在页面检查结果并导出完整候选

在“复盘改进” → “检查结果与导出候选”中选择方向，填写完整原输入目录/摘要与原 Agent 结果文件/SHA256 后显式检查。输入摘要可通过上方输入复读或原 `ergora workflow plumbing verify-input` 核实，结果文件与 SHA 来自原模型调用回执。该检查使用冻结输入中的原来源，独立于上方当前证据选择。

检查展示完整原请求与 Agent 回复，并可下载完整 `retrospective-checked.json`（其摘要对应原输入/结果/候选，独立于下载 JSON 的文件摘要）。来源变更须重新检查。null 候选无需导出；否则请先审阅完整候选，再填写新导出目录并显式提交（Skill 目录末级名称须等于候选名）。

导出会重新校验本次提交选定的项目/输入/结果/候选身份，再原子保存完整文件与可执行位；不覆盖已有目录，拒绝导出到冻结输入目录内。失败或回复丢失时保留先前目录，切勿自动重发，应先按各方向的原 CLI 检查已有目标，切勿删除目标强行重试。导出不执行导入、评价或采用，后续仍按各方向显式流程推进。

## 生成来源绑定的 Skill 复盘候选

准备已登记项目、可核验交接包以及该项目已导入的基线 Skill。`ergora project skill list my-project` 返回当前 `active` 的名称、摘要与修订（首次导入仅建立基线，不证明提升）。使用上节的选择 JSON 选定完整来源，并编写 UTF-8 `objective.txt` 说明改进目标。

冻结自定义只读作者及独立审查者清单。示例使用 `root/propose` 与 `root/review`，请以实际实例路径为准。作者按冻结格式返回提案，审查者读取完整已核对提案。

```bash
ergora workflow plumbing retrospective prepare my-project ./task-handoff.zip --selection ./selection.json --packet-sha256 PACKET_SHA --skill SKILL_NAME --digest BASELINE_DIGEST --head-revision HEAD_REVISION --objective ./objective.txt --manifest ./retrospective-manifest --instance root/propose --directory ./retrospective-author-input --max-prompt-bytes 500000
ergora workflow plumbing run-input my-project ./retrospective-author-input --backend codex --mode text-only --timeout 240
```

准备阶段核验同项目的完整原来源与当前活动 Skill，冻结全部 UTF-8 文件与可执行位、精确摘要/头修订、原失败/未知成本、目标及响应 schema。原 Skill 文件总计不超过 1 MiB，完整 prompt 另按所给上限校验；超限显式拒绝（请缩减选择或精简 Skill，绝不截断参考材料）。已准备输入保留其原快照，新准备会重核当前头。`prepare`/`check` 面向输出提案 JSON 的只读叶，也可选用自定义叶与受支持后端。

调用回执提供原 `result` 文件路径与 `result_sha256`，保留它们后检查该原结果：

```bash
ergora workflow plumbing retrospective check ./retrospective-author-input AUTHOR_RESULT --result-sha256 AUTHOR_RESULT_SHA > ./retrospective-checked.json
ergora workflow plumbing prepare-from-manifest ./retrospective-manifest root/review --task ./retrospective-checked.json --directory ./retrospective-review-input --max-prompt-bytes 500000
ergora workflow plumbing run-input my-project ./retrospective-review-input --codex-config ./inference.toml --mode text-only --timeout 600
```

作者的常规 `artifacts.response` 必须为匹配冻结 `proposal_schema` 的 JSON，包含对应来源 SHA、基线摘要/修订、精确选中材料引用、负结果、成本/不确定性与完整标准 Skill 文件建议；证据不足时可返回 `candidate: null`。检查返回完整原请求与 Agent 结果，校验可移植路径、元数据、目录内容身份与引用；它在离线状态下运行且不创建 State，即使源包或原 Skill 后续丢失仍可核验。`quality_evaluated: false`、`adoption_authorized: false` 与 `origin_authenticated: false` 保持显式：结构关联通过不是质量证据。

`check` 最多读取 8 MiB 原结果，为完整文件在响应字符串中的嵌套 JSON 转义预留空间。审查者通过上述原组合准备命令显式接收完整检查 JSON；该 preset 审查叶返回文本审查，切勿对其运行 `retrospective check`。后续完整 prompt 仍须独立通过原容量门禁，大结果可离线检查不代表能放入任意后续 prompt。静态 `depends_on` 不自动执行端口。内置作者与审查者使用满足定义下限的独立 Codex 会话，请在示例 `inference.toml` 中提供可信 provider 配置与环境凭据引用（其他后端示例仅适用于无此下限的自定义定义且仍须实际准入，同后端会话不构成异后端验证）。若检查或模型调用失败，保留原输入、运行与回复，切勿自动重发；原 Agent 记录始终是调用事实的权威依据。

审阅非 null 候选的完整内容后，取 `check` 返回的 `candidate_digest`，显式导出到末级名称等于 Skill 名称的新目录：

```bash
ergora workflow plumbing retrospective export ./retrospective-author-input AUTHOR_RESULT ./candidates/SKILL_NAME --result-sha256 AUTHOR_RESULT_SHA --candidate-digest CANDIDATE_DIGEST
ergora project skill import my-project ./candidates/SKILL_NAME --hypothesis '填写可检验的改进假设'
```

导出重新校验原输入与两个显式摘要，保存完整文件字节与可执行位，不执行文件、不创建 State、不查询实时来源，也不导入或采用。已存在目标、冻结输入内部目标、不可保留身份或无候选结果均会被拒绝；发布不会覆盖并发出现的空目录。失败仅清理本次私有暂存并保留已有目标。回复丢失时保留原输入/结果/候选摘要并检查已有目标，切勿覆盖或删除以绕过拒绝。显式导入须返回所选候选的摘要；若基线已存在，导入仅登记候选而不改变活动头。

使用维护者准备的可信评价器与评价集，在同一 suite 上评价基线与候选；模型提案中的 `evaluation_plan` 或自报评分不能当作可信评价集：

```bash
ergora workflow plumbing evaluation register my-project ./evaluation.json
ergora workflow plumbing evaluation run my-project BASELINE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation run my-project CANDIDATE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation compare my-project BASELINE_RUN_ID CANDIDATE_RUN_ID
ergora project skill adopt my-project --baseline-run BASELINE_RUN_ID --candidate-run CANDIDATE_RUN_ID --revision HEAD_REVISION --reason '审阅评价证据后的采用理由'
ergora project skill rollback my-project SKILL_NAME BASELINE_DIGEST --revision ADOPTED_HEAD_REVISION --reason '回退理由'
```

将占位符替换为 `register` 与两次运行返回的精确 suite 摘要与 run ID。`compare` 的 `eligible` 标志、完整可信证据、当前头与显式理由共同决定采用；若活动头已变化，原采用会被拒绝，应重选当前基线重新评价，而不能仅改修订号强推旧结果。`rollback` 使用采用后的头修订号，追加历史而不删除候选或旧评价。null 候选无需导出或强造改进。完整评价集与采用合同见[Skill 评价与采用](skills-and-evaluation.md#skill-候选评价与采用)。

## 生成来源绑定的记忆复盘候选

使用同一项目及完整交接。为记忆建议冻结只读作者清单，按需选择独立审查叶节点。

```bash
ergora project memory catalog my-project
ergora workflow plumbing retrospective prepare-memory my-project ./task-handoff.zip --selection ./selection.json --packet-sha256 PACKET_SHA --memory-id MEMORY_ID --revision MEMORY_REVISION --objective ./objective.txt --manifest ./memory-retrospective-manifest --instance root/propose --directory ./memory-author-input --max-prompt-bytes 500000
ergora workflow plumbing run-input my-project ./memory-author-input --backend codex --mode text-only --timeout 240
```

更正必须选用 catalog 中当前有效的精确 ID 与修订，陈旧、过期、已删或其他项目记录均被拒绝。新建记忆建议用 `--new-memory` 替代 `--memory-id MEMORY_ID --revision MEMORY_REVISION`，其基线显式为 null 且修订为 0。`prepare` 先核验完整原证据再观察权威记录，冻结完整正文、来源、到期时间与观察时刻（该观察不保证未来有效）。原 prompt 容量单独校验，超限显式失败且绝不截断正文。

取得作者回执中的原 `result` 与 `result_sha256` 后离线检查，再将完整检查 JSON 传给原审查叶：

```bash
ergora workflow plumbing retrospective check-memory ./memory-author-input AUTHOR_RESULT --result-sha256 AUTHOR_RESULT_SHA > ./memory-checked.json
ergora workflow plumbing prepare-from-manifest ./memory-retrospective-manifest root/review --task ./memory-checked.json --directory ./memory-review-input --max-prompt-bytes 500000
ergora workflow plumbing run-input my-project ./memory-review-input --codex-config ./inference.toml --mode text-only --timeout 600
```

作者在冻结 schema 下提供完整候选正文（最多 100,000 字符）、假设、适用范围与验证计划，或返回 null。原失败、未知成本与每条观察的精确材料引用保持不变；模型不能自行选择来源、到期时间或修订号。`check` 的 `save` 仅包含可供原记忆接口使用的完整正文、由整包 SHA 与选择 SHA 派生的固定来源，以及原 ID/`expected_revision`。`candidate_digest` 绑定完整保存内容与基线身份。离线检查不创建 State、不查询实时记忆、不认证来源作者，也不证明当前有效或质量提升。原结果上限 8 MiB，完整审查 prompt 另核容量。后端不可用时保留原调用事实，任何显式覆盖均须满足所选定义下限。

审阅非 null 候选的原证据与验证计划后显式导出：

```bash
ergora workflow plumbing retrospective export-memory ./memory-author-input AUTHOR_RESULT ./candidates/project-memory --result-sha256 AUTHOR_RESULT_SHA --candidate-digest CANDIDATE_DIGEST
```

新目录包含完整 UTF-8 原字节 `memory.txt` 与 `receipt.json`（命令同步输出回执）。将回执中的 `save.source.uri`、`save.source.revision`、`save.memory_id` 与 `save.expected_revision` 填入下方原保存命令，项目须与 `receipt.project` 一致。`memory save --text` 保留原始换行与全部 Unicode 字符（含开头 U+FEFF），手工输入也不会自动剥离该字符。目录发布拒绝已存在目标或冻结输入内部位置，不自动保存，不改原记忆或 ReMe 投影。回复丢失时先核对原目录/回执与文本 SHA，切勿覆盖或重复导出。

也可在控制台为同一项目打开“长期记忆”：新建候选点“新增记忆”，更正候选先核对回执中的原 ID/修订再在对应记录上点“更正”。在“正文 UTF-8 文件”中选择导出的 `memory.txt`（优先于文本框并保留完整 BOM 与换行），按回执填写来源 URI 与来源版本，显式核对到期时间后保存。非法 UTF-8 保持表单打开并报错；手工编辑文本框采用浏览器换行，未编辑的现有正文保留原字符串。

保存后窗口展示本次提交与原返回记录，点击右上角“刷新”读取最新状态。历史记录展示完整正文、来源与期限，可选中一条原修订显式恢复（追加新修订并保留该历史条目的到期时间）。遇更正冲突或异常回复时，先刷新核对原目录、ID 与修订号再决定是否重开表单：请求可能已执行，页面不会自动重发。删除不可逆清空全部历史正文与来源；投影同步与重建须在独立表单显式提交，远端可见性仍由所配后端决定。

```bash
ergora project memory save my-project --text ./candidates/project-memory/memory.txt --source SOURCE_URI --source-revision SOURCE_REVISION --id MEMORY_ID --revision MEMORY_REVISION
ergora project memory history my-project MEMORY_ID
ergora project memory restore my-project MEMORY_ID --from-revision BASELINE_REVISION --revision CURRENT_REVISION
```

新建记忆省略 `--id` 与 `--revision`，使用原保存返回的新 ID。更正省略到期参数将沿原所有者保留现有到期时间；即便候选生成后原记忆已到期，保存也不会续期或恢复召回，续期须在原保存中另作显式选择。原修订变动或被删会拒绝陈旧保存，须重选基线。若保存回复不确定，先检查 catalog/history，尤其避免重试创建重复新记忆。恢复追加原修订及其到期时间，已删内容无法恢复。本路径没有 Skill 式的可信评价集采用门禁：模型批准仅审查提案，验证与显式写入相互独立。工作流候选另遵循原定义修订合同。

## 生成来源绑定的工作流复盘候选

分别冻结只读提案作者清单与待优化的 `target-manifest`，保留后者的准确摘要。沿用 Skill 候选所需的同一项目、完整交接、选择文件与目标。

```bash
ergora workflow plumbing retrospective prepare-workflow my-project ./task-handoff.zip --selection ./selection.json --packet-sha256 PACKET_SHA --target-manifest ./target-manifest --target-digest TARGET_MANIFEST_DIGEST --next-version 1.0.1 --objective ./objective.txt --manifest ./workflow-retrospective-manifest --instance root/propose --directory ./workflow-author-input --max-prompt-bytes 1000000
ergora workflow plumbing run-input my-project ./workflow-author-input --backend codex --mode text-only --timeout 240
```

`--next-version` 须指定尚未占用的不可变根版本，不得覆盖既有版本。目标包的完整递归定义、资源正文、可执行位与目录（含空目录）均被冻结，文件总计最多 1 MiB；二进制、NUL 或超限内容直接拒绝且不截断。`target-digest` 使用原 manifest 的文件/可执行位身份，冻结的 `baseline.digest` 额外绑定完整目录，导出回执保留两者。准备成功后目标源丢失不影响离线检查。总 prompt 容量仍单独校验，按实际后端上限设置 `--max-prompt-bytes`。

```bash
ergora workflow plumbing retrospective check-workflow ./workflow-author-input AUTHOR_RESULT --result-sha256 AUTHOR_RESULT_SHA > ./workflow-checked.json
ergora workflow plumbing prepare-from-manifest ./workflow-retrospective-manifest root/review --task ./workflow-checked.json --directory ./workflow-review-input --max-prompt-bytes 1000000
ergora workflow plumbing run-input my-project ./workflow-review-input --codex-config ./inference.toml --mode text-only --timeout 600
```

作者与审查者读取完整祖先材料与前驱。后端选择与失败保留规则同上节 Skill 候选，静态依赖不自动执行端口。检查允许 `candidate: null`，否则校验原预览、完整资源、图与原授权，仅在自动清理的私有临时目录写入而不读写活动 State。首版仅允许修改根 description、已声明资源的无 NUL UTF-8 正文以及新增依赖边，保留原节点/引用/端口/权限/审查职责与既有依赖；如需改动这些结构，请走常规手工版本修订。

核对完整 `revision_preview` 与来源后，显式传入 `check` 返回的 `candidate_digest` 导出（空候选不可导出）：

```bash
ergora workflow plumbing retrospective export-workflow ./workflow-author-input AUTHOR_RESULT ./candidates/workflow-root --result-sha256 AUTHOR_RESULT_SHA --candidate-digest CANDIDATE_DIGEST > ./workflow-export-receipt.json
ergora workflow plumbing check ./candidates/workflow-root
ergora workflow import ./candidates/workflow-root
```

导出目录须为新目录，完整保留根定义包与引用身份；标准输出回执请另行保存，目录内不插入额外回执以免污染包身份。另一台机器须先具备相同子定义，原 `import` 会校验依赖与 ID/版本冲突。导入后按原步骤为新版本准备 manifest 并显式选用；回退只需重新选回原根/manifest，旧运行始终保留旧快照。导出、模型批准与图准入均不证明质量/性能评价或授权采用，效果比较仍须在相同可信工作负载下独立验证。

继续阅读：[Skill 评价与采用](skills-and-evaluation.md) · [管理项目记忆与共享案例](memory.md) · [修订与分享精确工作流版本](../definitions/workflows/revisions.md)。
