# 调用并汇总冻结的审查者

[English](../../review/invoke-and-aggregate.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 选择审查范围与粒度

只审查当前阶段和目标真正需要的内容。日常工作依赖所分派专家与其任务相称的自查和实际验证。仅当一批内聚变更已准备好集成或合并时，才启动独立的代码质量审查；不要常驻审查者，也不要为每一次准备步骤、环境绑定、文档修改或小型修复单独发起审查。一旦当前目标的证据已经充分，就应避免重复举证、重复测试与重复审查。

| 当前阶段 / 目标 | 必要检查与审查范围 |
|---|---|
| 优化试验 | 约定的模型 / 目标函数 / 精度不变量、数值与梯度正确性、可信 profile 及匹配口径的吞吐/显存证据、资源归属 / 预算 / STOP / 清理。除非直接影响当前正确性、性能或可靠性，否则推迟代码风格、目录整理与抽象打磨。 |
| 功能开发 | 当前函数与接口合同、真实调用方以及必要的失败与恢复路径。 |
| 环境准备 | 兼容性、可复现性与适用的冒烟检查，并如实给出当前可用性与未解决缺口。 |
| 文档变更 | 自查实际声明、引用与链接；不需要单独的常规审查者。 |
| 集成 / 合并 | 汇总后的当前目标 / 变更批次、语义所有权、最小必要 diff、必需的质量与测试检查以及精确的候选证据。 |

审查单元是准备集成的目标/变更批次，而不是单个文件、单次提交或准备步骤。一项特性的准备、环境绑定、实现、测试与小修通常构成一个批次；合同、服务端、客户端变更连同端到端测试应一并审查。仅在存在确实需要单独集成的可独立交付目标或合同，或整批变更过大而无法充分审查时才做拆分；没有通用的文件数或行数阈值。传输容量上限仍然适用，且不能将部分覆盖当作已完成审查。

集成审查时须提供原始需求、精确基线、完整变更以及实际验证结果。在同一批次内与同一位审查者闭环处理发现的问题和必要的复查，同时保留原始与最终候选及结果的身份。集成审查完成后释放审查者；状态登记与审查跟进本身不触发递归审查。当原正式多审查 FinalReviewDAG 已覆盖该批次时，它本身就是一次最终集成审查安排，不应再叠加一层同维度的外部审查。

在选择或冻结审查者之前先确定范围。一旦选定正式审查图，就必须保留全部必选成员、覆盖范围及声明的依赖顺序。与当前阶段无关的维度应记录为“延后”并说明原因，而不是凭空发明全维度门禁或删减已要求的合同。原有的确定性测试、数值 / 质量 / 性能 / 证据门禁、候选绑定、资源预算、STOP 与清理仍由各自原所有者负责。

### 选择工程审查档位

自动驾驶在 `engineering-review` 预设内选择工作流。你可以用 `--no-advance` 查看 `admission.diagnostics` 和路由。材料包摘要会列出行数、文件分类、生产子系统和安全相关路径。

| 启动选项 | 自动选择 | 显式选择 |
|---|---|---|
| `--review-tier` | 首轮材料包的增删行数合计小于 400、文件不超过 6 个、生产子系统不超过 1 个且未涉及安全、CI、构建或配置变更时，由两名审查者各负责两个维度。其他首轮审查使用四名专家。 | `small` 合并架构与代码质量、正确性与测试质量。`full` 每个维度分配一名专家。 |
| `--triage-prepass` | 直接调度已选审查者，大型变更也一样。 | 大型未测试草稿可在完整档位下用 `on` 初筛阻塞问题。`off` 跳过初筛。 |
| `--re-review-mode` | 仅调整测试或仅调整文档时，复核可沿用未受影响的批准记录。 | `targeted` 采用相同的安全条件。`full` 重新执行当前档位的全部审查。 |

三项默认均为 `auto`。配置文件使用 `routing.review_tier`、`routing.triage_prepass` 和 `routing.re_review_mode`。HTTP 启动请求将这三个字段放在顶层。设置 `workflow_version` 会固定所选工作流的 ID 和版本。使用预设时固定其根工作流。如果档位或初筛选择会改变其中任一值，准入会拒绝该请求。

跨子系统的大型变更建议使用 `--review-tier full`，让每个维度都有专人审查。`review_large_multimodule_scope` 只提示，不改变已选档位。需要深入审查时，可按模块或文件组划分材料包，并一起检查共享边界。

初筛只应对仅凭仓库内容即可证明的确定性缺陷要求修改。专家按[验证范围](../operations/autopilot.md#路由与恢复审查叶节点)判断回执缺失的影响。若在已检查的文件中偶然发现阻断问题，可以按分配给自己的维度上报。

初筛要求修改时，只有至少一项 P0/P1 引用了冻结材料包或已授权仓库视图中实际存在的代码行，且响应包含非空白证据，宿主才会暂停专家调度。其他异议保留在报告中，四名专家继续审查。格式无效的响应会暂停调度，等待修复响应合同。若为 `root/triage` 配置了 `after` 或 `both` 检查点，进入最终验收前仍须批准该检查点，中断恢复后同样如此。

遇到 `triage_short_circuit` 决策卡时，先查看原始问题和 `skipped_leaves`。运行 `ergora run decide RUN_ID continue_specialists --decision-id DECISION_ID` 可在本轮继续调度这些专家。HTTP 决策接口接受相同的动作和 ID。这次授权只能使用一次，原始异议和剩余预算继续生效。修复候选后，准备新材料包并[判断是否沿用既有异议](#复核既有异议)。

自动复核继承上一轮档位，初筛或配置变更要求完整覆盖时转为完整档位。即使位于测试或文档目录下，CI、构建和配置文件也要求完整覆盖。只有内置工作流、审查者定义和审查义务均一致，才能沿用批准记录。证据、预检结果或上下文有变化时，即使只修改了测试或文档也需重新审查。显式指定叶节点技能、检查点、输入投影或 `loop.revise_from` 会保留该审查者的执行。

度量反馈需要实验卡。准入时禁止将 `loop.feedback_node` 指向工程审查叶节点。初筛可能跳过全部专家，因此在初筛工作流中，`loop.revise_from` 和 `loop.revise_routes` 的所有来源与目标都只能指向 `root/triage`。

系统对比前后候选的文件对象和模式。仅修改测试时，复核测试质量及所有仍有阻断项的维度。仅修改 Markdown 或 reStructuredText 文档时，复核架构、代码质量及所有仍有阻断项的维度。配对中任一维度需要复核时，整对重新执行。修改生产代码、配置、混合变更或范围不确定时，全部执行。`carried_review_axes` 记录原始代理运行、轮次、原因和观察结果。只有实际调度的审查者生成新回执。

### 外层审查-修复大循环与跨模型交叉轮换

当 `engineering-review` 与外部编码执行器协作时，应将其视为持续迭代的**外层大循环**，默认不断推进直至 **没有未解决的 P0 或 P1 问题**才放行：

```text
Round 1 审查（配对或完整档位） -> 外部执行器修复剩余 P0/P1 -> Round 2 审查（跨轴互换模型） -> 修复 -> ... -> 0 P0/P1 放行
```

每次更新材料包后，启动新的 `engineering-review` 运行。指定 `--prior-review` 后，系统仅对本轮调度的专家比较上一轮已核验的实际模型家族与该轴的默认家族。两者相同时，该轴改用下一个可用家族。单轴回退、缺少历史或节点覆盖只影响该轴。全局或审查角色的模型、后端、推理强度覆盖及 `use_project_bindings` 会保留操作人指定的路由。

轮换仅用于纯审查工作流。系统按声明顺序检查不同家族的绑定，考虑 `routing.allowed_backends`、本机调用条件和目标轴的 `invocation_minimum`。检查不执行推理。可识别的家族包括 `gemini`、`gpt`、`claude` 和 `deepseek`。自动轮换无法执行时，`review_rotation_skipped` 列出原因和受影响的轴。用 `--no-advance` 查看 `review_rotation_active` 和冻结路由。

用 `--no-swap-review-models` 或 `routing.swap_review_models: false` 关闭轮换。用 `--swap-review-models` 或 `routing.swap_review_models: true` 强制交换未覆盖的轴，首轮也可使用。强制交换缺少可用的兼容家族时，准入会失败。

只覆盖超时时间时仍可轮换。所有轴均已指定路由时，强制轮换会失败。`routing.allowed_backends` 限制所有智能体叶节点，包括首轮审查和其他工作流。自动复审时，若默认后端被禁用或不可用，即使仅剩一个家族，系统也可选用许可范围内的兼容后端。

通过 HTTP 发起复审时，向 `POST /api/autopilot/runs` 提交上一轮运行 ID `prior_review` 和新材料包的 JSON 对象 `review_packet`。接口拒绝服务器路径，并沿用项目、基线和候选检查。命令行启动时指定 `--json` 或 `--stream-format ndjson`，启动错误会以一条 JSON 事件写入标准错误，退出码为 2。

### 复核既有异议

```sh
ergora run start ./review.json --review-packet ./updated-packet \
  --prior-review PREVIOUS_RUN_ID
```

对现有设计做增量修复时，用 `--prior-review` 串联各轮复审。架构转向、大幅删减代码或移除原先被审查的机制后，省略 `--prior-review` 发起全新审查，让审查者独立评估保留下来的设计。

提供上轮自动驾驶运行 ID 和同一项目的新材料包，保持原始需求、比较基线和验证范围不变。补充证据后，只要材料包的 `source_digest` 改变，即使候选 HEAD 未变也可复核。系统拒绝本次审查链已使用的摘要。系统重读原生回执，向审查者提供前次提交、修复涉及的路径及分派的问题。验收报告中的 `review_ledger` 以来源、清单、审查实例、Agent 运行、结果摘要和原始 UTF-8 字节区间的散列标识各条问题。后续观察通过 `origin_id` 显式关联。位置指纹只提示可能匹配。按回退后实际模型家族核对 `rotation_achieved`。 盲审叶节点无法接收预检或上轮证据，准入会拒绝这两种组合。

内置工程审查工作流声明 `"response_contract": "engineering-review-v1"`。声明响应合同的工作流至少要有一个直属 Agent。编译时，合同绑定到每个直属 Agent 叶节点。嵌套工作流各自声明合同。工具和未绑定的 Agent 无需遵循工程审查合同。复核保留每个未解决 P0/P1 的负责节点。内置工作流从初筛或配对审查转为专家复核时，各维度的专家接收对应问题。命令行同时显示维度、原审查者、运行和问题 ID。自定义工作流保留自己的审查者身份。自动验收要求每个历史阻断问题均经审查者核实，或由操作人在先前运行的最终批准中裁决。

复核简报始终内联未解决的 P0/P1 和必须逐项处置的 ID。历史较大时，审查者可通过 Task MCP 的 `read` 分页读取只读的 `history_artifact.uri`，查看分派给自己的历史问题、已清项和原始证据。重放会核对审查者身份、文件和完整历史的 `history_sha256`。纯文本模式要求内联简报能放入编译后的提示预算。

用 `ergora run status RUN_ID --format human` 查看准确标识。在最终批准时，用 `dismissed` 排除误报，或用 `accepted-risk` 接受已知风险。此操作会批准本次运行，保留原始审查结论，未列出的阻断问题留待后续复核。即使操作人已裁决全部阻断问题，人工验收的运行仍可同时显示 `completed` 和 `all_reviews_approved=false`。使用结果前请核对审查结论和各条裁决。测量采纳仍要求合格证据和独立批准。

```sh
ergora run decide RUN_ID approve --decision-id DECISION_ID \
  --adjudicate '{"finding_id":"FINDING_ID","disposition":"dismissed","reason":"调用方已拒绝空输入","evidence_ref":"caller.py:12"}'
```

把 `FINDING_ID` 换成完整小写摘要。可重复使用 `--adjudicate`，也可用 `--adjudicate-file PATH` 传入不超过 65,536 字节的 JSON 数组。每次批准最多裁决 64 个不同的 P0/P1。可选的 `actor` 默认为 `operator`。下一轮核对决策日志并保留来源运行、决策标识和时间。简报只为仍有阻断问题或本轮未清 P2 的审查保留原始证据。

联合裁决前请逐条核对。可读状态仅在至少两位不同叶节点或维度审查者命中同一位置时建议跨叶分组（同一叶节点在同一维度上的多条问题绝不自聚）。分组跨行匹配同一文件中规范化后的精确符号或补丁块（含 `line: 0`），并在同一文件同一行上统一不同锚点格式（省略锚点、符号、补丁块），仅当该行存在冲突的显式符号时取消按行合并。相邻行仅供浏览。复制建议中的标识，并将示例理由和证据替换为实际内容。

```sh
ergora run decide RUN_ID approve --decision-id DECISION_ID \
  --adjudicate '{"finding_ids":["FIRST_ID","SECOND_ID"],"disposition":"dismissed","reason":"两个调用方都拒绝空输入","evidence_ref":"caller.py:12-24"}'
```

每项使用一个 `finding_id` 或含 2 至 64 个不同标识的 `finding_ids`。联合裁决必须提供当前显示的决策 ID。可选的 `cluster_id` 会校验整组标识，改动成员后请移除此校验值。整次提交合计最多 64 个标识。任一重复、过期、已被替代、已清除或非阻断的目标都会导致整次提交被拒绝。系统逐条记录裁决，保留原审查者和维度。HTTP 最终批准请求可通过 `finding_adjudications` 传入相同数组，并可用 `slice_budget_waiver` 说明豁免理由。

上报 P0/P1 前，先根据保护条件和调用方尝试反证。每个阻断问题都需写明非空白的 `trigger` 和 `fix`，P2 可省略两项。单维度审查可省略 `axis`，配对审查和初筛必须为每项填写规范维度。精确展示分组保留不同触发条件。响应有误会阻止验收。检查和重试方法见[审查恢复](../operations/autopilot.md#路由与恢复审查叶节点)。

在 `artifacts.response` 的 `dispositions` 中逐一回应分派的未解决阻断问题，每项提供 `finding_id`、`state` 和非空的 `evidence_refs`。审查者只能通过 `verified` 解除阻断。不得对已裁决的问题再次提交处置。如需升级，须提交新问题，提供 `origin_id`、`basis: new-evidence` 和范围内的决定性证据。已声称修复但未核实时用 `fixed`，其余 `open`、`disputed`、`deferred` 也保持阻断。再次上报未解决的阻断问题时，用 `basis: unresolved` 和当前 `origin_id`，同一来源仅可使用一次。新问题取代原问题。核实或裁决时，沿 `superseded_by` 找到当前标识，不得对 `superseded` 问题返回处置。修复引起的回归或范围内的新决定性证据分别用 `regression` 或 `new-evidence`，并填写 `justification`、`contract_violation`、`material_consequence` 和 `evidence_refs`。关联的 P2 升级必须有新证据。审查者不执行修复命令。

## 移交至领域或专项审查叶节点

安装 `engineering-review`，对同一候选执行架构、代码质量、行为正确性与测试质量审查。审查预训练或后训练时，可为[自定义定义](training.md)添加领域 Skill。每个叶节点的专长、祖先材料和权限由冻结组合决定。

以下以本地材料包与 `root/architecture` 为例。将 `<version>` 替换为安装回执中的 `root.version`。用选定根的权限和上限编写 `review-grant.json`，参阅[完整清单格式](../definitions/workflows/compose.md#保存和分享完整组合)。使用清单回执中的 `MANIFEST_DIGEST` 与原材料回执中的 `PACKET_SHA256`。

```bash
ergora workflow install-preset engineering-review
ergora workflow plumbing prepare-manifest ergora-orthogonal-review '<version>' \
  --grant ./review-grant.json --directory ./reviews/engineering-manifest

ergora review manual prepare-input ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --instance root/architecture --max-prompt-bytes 1000000 \
  --directory ./reviews/architecture-input > ./input-receipt.json

ergora review manual verify-input ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest-digest MANIFEST_DIGEST \
  --input ./reviews/architecture-input --input-digest INPUT_DIGEST
```

对于外部 PR / MR，将材料目录替换为完整的外部来源目录并使用 `--source-kind external --source-sha256 SOURCE_SHA256`，以保留完整平台观察及其内部来源材料包。一次准备仅生成所选叶节点的输入。

新生成的目录是原格式的完整组合输入。`task.txt` 包含原始需求、全部源码 / 显式上下文 / 祖先规范 / 检查、外部观察以及选定的来源与 manifest 身份；`prompt.txt` 附加完整的祖先模板材料。从新回执中获取 `input_digest`；完整 prompt（包含 JSON 编码与材料）上限为 1,000,000B，可通过 `--max-prompt-bytes` 设定更小的上限。超出上限会显式失败，绝不截断材料。需要未运行前驱节点、拥有写 / shell / 网络权限，或缺少材料包中任意源文件读取权限的叶节点也会被拒绝。

`verify-input` 会使用独立来源摘要重新读取完整材料，再与固定输入中的任务和 `input_digest` 核对。`manifest_digest` 保留任务中的原始选择声明；该命令不重新读取原始 manifest，也不独立认证其来源。首次 prepare 会直接检查原始 manifest 和编译后的图；共享时请提供可信的输入摘要。如果仅剩输入目录，可使用 `ergora workflow plumbing verify-input` 校验其自身完整性，而无需复核原始来源材料包。

实际调用前，请先按[单叶调用](../definitions/workflows/leaf-calls.md#调用准备好的叶)登记项目并配置可用后端，用 `ergora workflow plumbing check-input` 检查准入，再用 `ergora review manual run-input` 在派发前复核来源。内置 `engineering-review` 默认采用 2+2 异构组合：`architecture` 与 `code-quality` 默认绑定 `antigravity-cli`（`gemini-4-neon-xhigh`、`effort: "xhigh"`，要求 Linux 或 WSL2），`correctness` 与 `test-quality` 默认绑定 `codex`（`gpt-6.3-astra`、`reasoning_effort: "xhigh"`）。在原生 Windows 上，或当更换叶节点的提供方或选择不同于其 `invocation_minimum` 的替代模型时，须同时传入 `--allow-provider-switch`、目标模型、满足映射下限的 `--effort` 与 `--backend-reason`——例如在已登记项目 `demo` 中将默认使用 `antigravity-cli` 的 `architecture` 叶切换至 Codex：

```bash
ergora workflow plumbing check-input demo ./reviews/architecture-input \
  --mode text-only \
  --backend codex --model gpt-6.3-astra --effort xhigh \
  --allow-provider-switch --backend-reason "操作者选择了可用的审查后端"
ergora review manual run-input demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 --manifest-digest MANIFEST_DIGEST \
  --input ./reviews/architecture-input --input-digest INPUT_DIGEST \
  --mode text-only \
  --backend codex --model gpt-6.3-astra --effort xhigh \
  --allow-provider-switch --backend-reason "操作者选择了可用的审查后端" --timeout 240
```

后端认证、受支持模式与实际能力仍遵循原有的准入检查。运行回执中的 `input_digest` 应与所选输入回执一致。执行者与审查者优先使用不同后端；回退至同一后端时须记录实际原因，不得将同后端调用称为异构审查。结果与完整冻结输入保留在原运行记录中；发生失败或未知结果时应先读取该原运行，不要自动重复调用。此入口仅处理单叶审查输入，不授予任何正式候选或平台批准。

调用完成后，使用 `ergora workflow plumbing graph leaf demo RUN_ID > ./original-run.json` [按精确 ID 读取](../definitions/workflows/leaf-calls.md#按精确-id-读取原组合运行)完整的原始输入与结果，核对 `run.input_digest` 与所选回执以及各项 `available` / 原始状态。它不会补跑缺失分支，也不会自动再次调用模型。

## 汇总完整的多分支审查

使用同一材料包和清单调用各个必需叶节点，将原运行 ID 写入 `review-runs.json`：

```json
{
  "root/correctness": "CORRECTNESS_RUN_ID",
  "root/architecture": "ARCHITECTURE_RUN_ID",
  "root/code-quality": "CODE_QUALITY_RUN_ID",
  "root/test-quality": "TEST_QUALITY_RUN_ID"
}
```

然后生成完整的 JSON 报告，或基于同一观察生成 Markdown 报告：

```bash
ergora review report demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --runs ./review-runs.json > ./review-report.json

ergora review report demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --runs ./review-runs.json --format markdown > ./review-report.md
```

对于外部 PR / MR，同样选择完整的来源目录、`--source-kind external` 和 `SOURCE_SHA256`。报告会根据显式 manifest 中的全部 Agent 叶节点列出预期成员，校验每条原始输入的实例路径、完整编译图与来源任务、原始 prompt 及结果 SHA，再按可信审查者结果合同解析意见。同时支持单叶与自定义嵌套只读审查模板；每个叶节点都必须直接读取根任务，不能跳过顺序前驱。定义中的专长/后端与原运行中的实际绑定/选择原因分别保留；读取历史记录不需要当前后端、认证、Git 或网络。

`coverage` 分别报告 `expected`、`selected`、`verified` 和 `completed`；`complete` 要求每个预期叶节点都具备可核验的证据且原始状态为成功（`succeeded`）。整体 `approve` 要求覆盖完整且所有叶节点均给出 `approve`；任何 `request-changes` 都会被保留，并使完整报告的结论成为 `request-changes`。缺失选择、未知运行、失败或运行中的记录、错误来源或损坏的原件都会使整体结果处于未完成（incomplete）；此时 `request_changes` 仍会列出已核验的反对分支，完整回复和错误保留在各分支中。未知实例或重复的运行映射会被直接拒绝；一次运行不能充当多个专家席位。

协调者还必须阅读每位审查者的完整回复，将原始工具决定/覆盖度与文本合同是否完整分开记录：输入身份/覆盖情况、当前阶段/目标与必要需求/规范范围、证据缺口、带理由的延后标准以及后续任务。预训练和后训练的领域分支与通用分支均从各自外层根继承这份共享合同。缺失项须显式标记为合同缺口并要求补齐；非空 schema、`approve` 决定或成功的进程退出都不能推断当前阶段的全部必要义务均已覆盖，且原始工具决定保持不变。后续提案可能分批到达，或在前一批排队/运行期间到达；监督者将其登记为带有依赖、资源与验收标准的显式后续任务，并保持当前冻结图、槽位、原始时钟、余额与清理预留不变。未知结果只能针对原作业/原运行对账，不能重发。未执行的提案没有作业 ID；[两批交接示例](../../../examples/composition/pr-review-selected/supervisor-handoff.example.md)不提供队列后端或执行授权。

只要成功返回观察结果，报告命令就返回退出码 0；脚本必须检查 `coverage.complete`、`decision` 和各分支的原始状态。单份结果默认上限为 8,388,608B；如需重新读取更大的结果，请显式调大 `--max-result-bytes`。超限分支会被标记为不可校验，绝不截断。重新生成报告只读取原始运行：不补齐缺失叶节点、不重发失败或未知调用、不回写平台、也不授予正式批准；最终验收仍由该运行的显式人工裁决决定。Markdown 报告包含每一条已核验的回复以及完整的 JSON 观察；共享时请保持项目原有的源码访问边界。

对原始运行记录与结果的 JSON 观察同样要求所有数值为有限数，并遵循定义文档既有的结构容量上限（64 层嵌套 / 100,000 个值）。`NaN` / `Infinity`、指数溢出或超出结构容量上限会显式令该分支不可校验，而不会导致单个分支破坏整份导出。结构容量与结果字节上限分别检查；调大字节上限不会放宽结构容量。原始文件与摘要保持不变，不做截断、改写或自动重调。

## 独立校验单条发现

当需要独立意见来消除某项具体不确定性时，可从一次已成功的来源绑定审查运行中选出单条发现。使用一份独立的组合定义，其中包含一个只读 `inspector` 节点，其 `task` 直接来自根输入，且冻结的 Agent 定义与原审查者不同。在该 Agent 包中声明 `roles: ["inspector"]`、一个受支持的 `text-only` 后端，以及一条包含“仅基于所提供的任务独立校验选定的发现。”的指令文件。使用 `ergora workflow agents import ./finding-inspector` 导入，并用返回的摘要固定其 Workflow 引用。[自定义组合](../definitions/workflows/compose.md) · [Agent 定义包](../definitions/agents.md)

将以下内容保存为 `./finding-validation/workflow.json`，并填入已导入包的 Agent ID、版本与摘要。

```json
{
  "schema_version": 1,
  "id": "finding-validation",
  "version": "1.0.0",
  "description": "独立核查单条原始发现",
  "resources": [],
  "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []},
  "limits": {"depth": 2, "instances": 4, "concurrency": 1, "material_bytes": 8192},
  "inputs": ["task"],
  "outputs": {"result": {"node": "inspect", "output": "result"}},
  "nodes": [{
    "id": "inspect",
    "ref": {"kind": "agent", "id": "finding-inspector", "version": "1.0.0", "digest": "AGENT_DIGEST"},
    "role": "inspector",
    "depends_on": [],
    "inputs": {"task": {"input": "task"}},
    "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []}
  }]
}
```

使用 `ergora workflow import ./finding-validation` 导入工作流，再通过 `ergora workflow plumbing prepare-manifest finding-validation 1.0.0 --grant ./validator-grant.json --directory ./reviews/validator-manifest` 冻结它。授权文件中填入相同的权限与限额并加上 `schema_version: 1`，从返回的 `digest` 获取 `VALIDATOR_MANIFEST_DIGEST`。

使用 `ergora workflow plumbing graph leaf` 获取原始结果 SHA256 与完整的 `result.document.artifacts.response`。将选中的实例路径、运行 ID、结果 SHA256 以及从 0 开始的左闭右开 UTF-8 字节区间保存到 `finding.json` 中。对于字符位置 `start` 和 `end`，其字节偏移量分别为 `len(response[:start].encode("utf-8"))` 和 `len(response[:end].encode("utf-8"))`。

```json
{
  "instance": "root/correctness",
  "run_id": "ORIGINAL_RUN_ID",
  "result_sha256": "ORIGINAL_RESULT_SHA256",
  "response_span": [25, 100]
}
```

```bash
ergora review manual prepare-finding demo ./reviews/candidate-01 \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./reviews/engineering-manifest --manifest-digest MANIFEST_DIGEST \
  --finding ./finding.json --validator-manifest ./reviews/validator-manifest \
  --validator-manifest-digest VALIDATOR_MANIFEST_DIGEST --max-prompt-bytes 1000000 \
  --directory ./reviews/finding-input

ergora workflow plumbing check-input demo ./reviews/finding-input --mode text-only --input-digest INPUT_DIGEST
ergora workflow plumbing run-input demo ./reviews/finding-input --mode text-only --input-digest INPUT_DIGEST --timeout 240
```

上述两条命令均需使用准备回执中的 `input_digest`。校验者会收到原文主张、其完整身份以及完整的原始来源材料包。准备好的任务要求在常规 `inspector` 回复字符串中返回一个 JSON 对象，须包含 `verdict`（`confirmed`、`disproved` 或 `inconclusive`）、非空 `reason` 以及 `evidence` 数组。给出明确结论（`confirmed` 或 `disproved`）的回复须至少引用一处已包含的文件，指明 `side`（`base`、`diff_base` 或 `head`）、`path` 以及从 1 开始的闭区间 `start_line` 和 `end_line`。若结论为 `inconclusive`，请在 `reason` 中说明缺口，无法给出源码引用时使用空数组。

如需将该观察纳入完整报告，在常规的来源、manifest 和原始运行选择之外提供 `--finding-validation ./validation.json`。在 `validation.json` 中填入完整的 `finding.json` 对象作为 `finding`，以及目录路径 `validator_manifest`、`validator_manifest_digest`、准备得到的 `input_digest` 和校验者的原始 `run_id`。同时在 `--runs` 中保留被选中的原审查者运行。

请分别检查 `finding_validation.status` 和 `verdict`。已完成的 `inconclusive` 观察会记录源码缺口；未完成的观察会给出错误原因，并保留任何已核验的引文或可读的原始结果。若已保存的校验节中包含非法 UTF-8 文本，会被标记为不可用并以转义 JSON 展示。报告会核验精确的来源与 blob 引用；在采信该建议意见前，请先判断这些引用是否真正支持其结论。无论单条发现的校验结论如何，原始决定、反对意见、覆盖度与完整回复都会保留在报告中。对于显式保存的外部来源，配合 `--source-kind external` 同样适用此路径。

## 覆盖范围、限制与进一步审查

- Git 读取会禁用 replace objects、hooks、textconv、外部 diff 和隐式延迟 fetch，清除继承的 `GIT_*` 环境变量，且不会检出或执行目标脚本。文件文本及其中包含的指令仅作为审查材料，不授予任何权限。
- 初始版本仅采集常规 UTF-8 Git 文件与可移植的相对路径。二进制或非法 UTF-8 文件、符号链接、gitlink / 子模块、LFS 指针以及缺失对象会导致整个材料包被拒绝；不会自动读取它们引用的工作区或远端内容。
- 完整 Git 材料默认上限为 5,000,000B，可通过 `--max-source-bytes` 调整至最高 10,000,000B；该上限同时限制每项 Git 输出及去重后 blob 批次（含批处理头部）的总字节数。需求与全部证据共享 10,000,000B 读取预算，最多包含 500 个证据文件。最终 JSON（含 diff、需求与证据）另有 10,000,000B 独立上限，且最多可选择 500 条路径。超限输入不会被截断，也不会以部分成功形式发布；在清单可用时，错误信息会列出本次尝试无法保证覆盖的全部选择项。请调整选择项、容量或候选提交后生成新的材料包。
- 证据由操作者提供的原件组成。本命令不执行检查，也不确认其绑定的提交、执行环境、签名或真实性；未提供证据则为空。后续审查与既有的可信验证流程负责判定检查可信度、必需材料是否齐全以及尚缺哪些运行。
- 材料采集与输入准备本身不提供模型审查、正式候选批准或平台 approve。领域专长可通过上文入口显式调用，随后基于原运行汇总跨分支的建议报告；源码材料与模型意见不能证明预训练或后训练的语义验收。

Linux 支持原子目录发布；原生 Windows 实现随同一 CLI 提供，平台边界详见 [Windows 指南](../install/windows.md)。此独立入口不改变完整正式开发执行对 Linux / WSL2 的约束。材料包含完整的项目源码与检查信息；仅应通过该项目授权的存储与审查渠道共享。

继续阅读：[准备并校验精确的审查材料](materials.md) · [从原证据生成报告](evidence-reports.md)。

需要按文件查看结构化发现时，将各行传给 `ergora.interfaces.terminal.autopilot_cli.group_review_findings(findings)`。返回值按文件分组，组内按严重程度排序，没有文件位置的发现列入末尾的 `(general)` 组。多名审查者指出同一行时，仍保留独立叶节点与 Agent 运行标识。
