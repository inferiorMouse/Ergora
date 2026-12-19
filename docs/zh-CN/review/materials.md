# 准备并校验精确的审查材料

[English](../../review/materials.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

`ergora review` 会将精确的本地 Git 变更保存为完整、可离线读取的材料包（packet）。它还可以读取显式指定的 GitHub / GitLab PR / MR 来源，并将其绑定到同一个来源材料包中。材料采集和审查输入准备不需要 Agent 登录、项目登记、数据库或 Temporal；实际的模型调用通过现有的组合入口执行。有关完整报告以及远端评论的适用范围，请参阅[调用并汇总冻结的审查者](invoke-and-aggregate.md#覆盖范围限制与进一步审查)。

## 可选离线检查

```sh
ergora review import-preflight --packet ./review-packet --sarif ./report.sarif --output ./preflight.json
ergora run start ./review.json --review-packet ./review-packet --preflight ./preflight.json \
  --review-tier full --leaf-skill root/correctness=ergora-security-review
```

配置应只包含审查者。可重复使用 `--sarif` 导入 SARIF 2.1.0，或用 `--checks` 导入形如 `{"checks":[{"check_id":"tests","status":"passed","executed":12}]}` 的 JSON。最多读取 64 份报告，共计 10 MB。导入器不执行扫描器，也不访问远程引用。输出必须放在材料包目录外。使用候选提交的仓库视图时选 `--subject head`，否则默认使用材料包摘要。验证范围也应与配置一致，需要时指定 `--review-scope verified-ci`。

预检包绑定材料包、候选、检查对象、范围和报告摘要。排序后的汇总含省略数，限 16,384 个 UTF-8 字节。缺失的报告计入 `unavailable`。导入报告标为 `operator_attestation` 和 `authority_effect: none`，只有独立核实的固定检查可证明覆盖。准入预览在 `security_surface_touched` 列出路径和原因。只有显式选择才固定可选技能。[配对审查](invoke-and-aggregate.md#选择工程审查档位)可用 `--review-tier small` 并将技能挂载到 `root/correctness-and-tests`。

## 浏览冻结的对比材料

摘要的 `diff_index` 将规范变更映射到补丁中从零开始、左闭右开的 UTF-8 字节区间。重命名的两个路径可共用区间。索引有歧义时查看完整补丁。拥有工作区读取权限时，可通过 Task MCP 用 `read("packet/diff_base/src/model.py", start_line=20)` 查看实际对比起点，用 `packet/base/` 查看目标分支末端，用 `read("packet/head/src/model.py", symbol="Model.step")` 查看候选。缺失或排除的文件不可读。每页最多 65,536 字节，仍受响应上限约束。符号查询限 256 KiB 和 512 个声明。元数据和单侧读取都不抵扣必读补丁覆盖。

## 准备材料

首先按照[安装手册](../install/linux.md)安装包含此命令的版本，并确认 `ergora review --help` 可用。需要 Python 3.11+ 和 Git 2.43+，且源仓库必须已包含所有必需的本地对象；此命令不会执行 fetch。需求文档与可选的原始检查文件必须是不含 NUL 字节的 UTF-8 文件，原始换行符会被保留。

将原始需求保存为持久目录中的 `request.md`，写明目标、语义不变量与预期检查。显式选择与实际变更相关的调用方、配置和本地规范；该命令不会自动推断所有依赖。下面命令中的 `BASE_FULL_SHA` 是目标分支提交，`HEAD_FULL_SHA` 是候选提交。`prepare` 和 `plan` 都接受无歧义的十六进制缩写，保存时记录完整提交 ID。`--repository-id` 是操作者声明的标识（例如 `github.com/org/project`），既不会从远端自动推断，也不会进行身份认证。

```bash
ergora review prepare /path/to/project \
  --repository-id github.com/org/project \
  --base BASE_FULL_SHA --head HEAD_FULL_SHA \
  --requirements ./request.md \
  --context src/caller.py --context config/training.toml \
  --evidence ./baseline-check.txt --evidence ./candidate-check.txt \
  --directory ./reviews/candidate-01 > ./reviews-receipt.json
```

`--context` 和 `--evidence` 可以重复指定，也可以省略。上下文必须是相对于仓库的**精确常规文件**，且至少存在于 base、比较起点或 head 之一中；不支持选择目录。材料包从三个提交读取变更和上下文文件，只将其中实际存在的常规祖先 `AGENTS.md` 文件加入范围。合计上限为 500 个不同路径。超限时可用 `plan` 或 `compaction-index` 拆分审查。工作区、暂存区和未跟踪文件不会被采集；需求与证据是从上述显式指定的本地文件读取的，切勿将其误认为 Git 中的版本。

默认情况下，系统会计算唯一的 merge-base 并保存为 `diff_base`；`base` 保留原始目标分支顶端提交，`head` 保留候选提交。分叉后这三个 ID 可能各不相同。显式使用 `--comparison base` 可直接比较两个提交。存在多个 merge-base 时不会静默任选其一；若没有共同祖先，默认模式会失败，核对需求后可显式改用直接比较。原始变更清单使用 `--no-renames`，以删除和新增记录重命名并保留两侧原始内容。文本差异使用有界相似度检测（`--find-renames=50% -l1000`）展示重命名。

标准输出为回执，材料目录中仅包含 `packet.json`。`packet_sha256` 是该文件的**字节摘要**；共享材料时请通过另一条可信通道提供该摘要。目标目录必须是全新目录；即使已存在空目录也不会被覆盖。新的 head、选择项或需求应放入新材料包，旧材料包保持不变。

## 审查单个提交

```bash
ergora review repo-health --repo PROJECT_DIR --rev HEAD --out audit --json
```

里程碑审查时，命令将本地引用或提交解析一次，默认使用 `HEAD`，离线读取已跟踪的 Git 对象。默认输出简报。`--json` 输出最多 64 KiB 的确定性摘要。可用 `--out` 原子发布到新目录。表格超过摘要预算时，按 `repo-health.json` 中的 SHA-256 核对 `details.json`，详情上限为 32 MiB。`truncated` 为真时仍可通过 `counts` 查看总量。将摘要附加到同一提交的审查中。全部提示的 `authority_effect` 均为 `none`。

清单覆盖所有已跟踪路径。Python 分析包含测试，读取普通 `.py` 文件，单文件上限为 1 MiB，合计 128 MiB。每棵语法树上限为 250,000 个节点，深度上限为 256。路径会转义反斜杠和无效的 UTF-8 字节。通过 `coverage` 查看遗漏。

运行时依赖图包含延迟导入，仅排除可确认的正向 `TYPE_CHECKING` 分支。边表保留运行时导入和仅用于类型检查的导入。静态 AST 分析检查词法绑定。除规范写法外，别名必须先在模块或当前及外层函数体中无条件导入。任一作用域的冲突绑定会使该名称在整个文件中失效。可能在类中改名的私有别名（如 `__check`）也不能用于排除分支。

通配导入、直接写入或删除 `TYPE_CHECKING` 属性都会使整个文件保留这些运行时依赖。如果仓库根目录或 `src/` 下的 `typing.py` 或 `typing/__init__.py` 遮蔽标准库，整个提交都保留这些依赖。静态 AST 分析不追踪通过 `setattr`、`vars`、`sys.modules` 或 `exec` 进行的运行时反射和动态修改。参见[R6 源码验证，448 项通过](../delivery/foundation-hardening.md#离线审查计划)。

目录投影单独处理 `__main__.py` 入口。扇入和扇出统计去重的运行时邻居，目录源码行数仅统计直接模块。静态分析可能遗漏动态导入和名称歧义。

检查少于 35 行或超过 600 行的模块、至少三个元素的定长元组形参，以及前五条语句中对形参的直接解包。调用处匹配到元组字面量会提高解包项排名。提出修改前，人工核对具名元组、透传函数和共用操作的调用点。

加上 `--churn-days 90` 可按目标提交的提交时间向前统计历史。一次遍历最多计入 4,096 个提交，输出上限为 16 MiB，超时为 60 秒。通过 `coverage.churn` 和 `coverage.limitations` 查看历史缺口。同一提交对当前路径最多计一次，不追踪重命名。Python 优先级为触及次数乘以文件内最大函数分支数加一后的值，规模单列。其他路径仅列触及次数和字节数。

## 拆分大型审查

开发工作区配置 `inputs.extra.review_base` 后，自动驾驶在派发前检查从该基线到启动时 HEAD 的已提交变更。人类可读状态会显示预警或硬限制超限，并在有写入节点时建议相应技能。拆分前可用 `ergora review compaction-index --repo PROJECT_DIR --base BASE_OID --head HEAD_OID --json` 查看 Python 调用方、重复代码和包装函数。

在 `dev-loop` 或 `troubleshoot-loop` 中压缩变更时，为 `ergora run start` 同时添加 `--leaf-skill root/develop=ergora-mr-compaction` 和 `--leaf-skill root/review=ergora-mr-compaction`。索引只提供线索。删除前核实调用方，并让独立审查者确认保留下来的测试能捕获原故障。[最佳实践](../operations/best-practices.md)

完整材料包超出限制时，指定本地提交范围和新目录。`plan` 支持用 `--output-dir` 作为 `--directory` 的别名。

```bash
ergora review plan PROJECT_DIR --repository-id PROJECT \
  --base BASE_OID --head HEAD_OID --comparison merge-base \
  --directory review-plan --target-loc 1500 --max-loc 2500 \
  --max-diff-bytes 150000 --max-files 20 --emit-slices
```

示例使用默认上限。直接比较两个提交时改用 `--comparison base`。`plan.json` 将每项变更计入一个主分片，重命名保留新旧路径。规划器优先安排 Python 依赖和共享配置，将循环依赖放在一起，并尽量合并相邻文件及配套测试。检查 `oversize_indivisible` 和 `exceeded_limits` 以定位超限的单文件或循环依赖。最多处理 20,000 项变更，Git 合并输出上限为 128 MiB。 若 Git 因候选过多而跳过穷举式重命名检测，`limitations` 会记录 `rename_detection_truncated`。未配对的删除和新增仍各自计入清单。

交互式 `plan` 和 `compaction-index` 将 `HEAD` 等本地引用解析成完整提交 ID，拒绝歧义引用。冻结材料的 `prepare` 仅接受十六进制提交 ID 或唯一的十六进制前缀。两者按[单提交审查规则](#审查单个提交)仅跳过可确认的正向 `TYPE_CHECKING` 分支，保留 `else` 分支。超限循环的 `cycle_edges` 按顺序列出最多 100 条边，区分模块或类中的导入（`top_level`）和函数内的导入（`lazy`）。

计划文件和接口索引各限 128 MiB。`interface_index.json` 列出路径和候选版本的公开 Python 声明。`api_changes` 比较 `diff_base` 与 `head` 的顶层公开签名。签名变更会记录旧签名移除和新签名新增，变量只比较名称。两端各限 32 MiB，每个文件最多 256 KiB。请核对 `api_skipped` 和未解析的导入，并单独构建和测试每个分片。

`--emit-slices` 额外生成 `slices/*.json` 和原始 `.patch`。先核对 `patch_sha256` 和 `evidence_attachable`，再用 `--evidence-file` 配合 `--repo-view HEAD_OID` 提交不含 NUL 的 UTF-8 补丁。标志按单文件 4 MiB 检查，具体工作流可能更严格。分片仅覆盖部分审查材料。

将材料包目录或其中的 `packet.json` 传给 `ergora review hotspots`，即可查看 `test_hygiene` 提示。它会标出跨度达到 100 行的变更测试（计入新增且仅调用一次的辅助函数）、嵌套辅助函数、按字面量替换私有符号、调用导入的私有符号、过宽或使用兜底匹配的 `pytest.raises` 以及缺少可见断言的测试。你可以对比变更的字面量参数行数（`param_rows`）和新增测试定义数（`new_defs`）。每类最多提供三个位置。

`prepare`、`inspect` 和 `collect` 在摘要中自动返回提示。附件策略允许时，Autopilot 会将提示提供给非盲审的审查者，并把当轮已提交变更的提示记入 `change_metrics.round.test_hygiene`。提示标有 `"authority_effect": "none"`，不会改变材料包字节、绑定来源的审查任务、预算判定或验收条件。

材料包摘要、`hotspots` 和工作区捕获最多选择 64 个变更的 Python 测试路径。缺失对象和超过 512 KiB 的文件不占名额，后续路径可以补位。前后版本合计上限为 2 MiB，即使多个路径共用对象也逐一计费。先处理内容变更，最后处理仅模式变更的文件。按目录名称排序后轮流选取，目录内先看增删行数，行数相同时优先新增文件，再按候选文件大小降序和路径升序排列。测试文件最多允许 80,000 个 AST 节点，生产文件最多允许 50,000 个。

解读计数前应检查 `status`、`skip_counts`、`omitted_examples` 和 `truncated`。每种原因最多列出五个经过清理的路径样例。`hotspots` 在 2,048 字节内先为测试覆盖情况预留空间，再按排名保留热点条目，最后补充测试样例。即使调低上限，仍能看到覆盖状态。超过 200 个 Python 文件上限的路径计入跳过数量。工作区捕获的候选与材料包不一致时，审查者不会收到原材料包的测试提示。

在 `plan.json`、压缩索引和仓库审查报告中查看 `coverage`，在 `test_hygiene` 中查看相同字段。各报告分析的 Python 范围不同。审查计划覆盖候选提交中的变更模块，仓库审查覆盖整个修订。压缩索引将候选提交的整体覆盖情况与 `coverage.base` 中变更的基线源码分开统计。候选提交已完成分析而基线有遗漏时，整体状态为 `partial`。

`ok` 表示存在适用输入且分析完成，`not-applicable` 表示没有匹配的路径，`partial` 表示已完成部分分析但存在遗漏。没有成功分析的路径时，预算或能力限制标为 `unavailable`，无效源码标为 `error`。展示截断独立记录。识别出的非 Python 测试在测试提示的 `unsupported_paths` 和 `omitted_paths` 中各计一次。在预算范围内扫描变更的 Rust 文件，识别 `#[cfg(test)]`、`#[test]` 和 `#[tokio::test]` 等属性。内联测试不改变生产代码的行数统计。可查看 `non_python_code_paths` 判断其他文件是否可能包含内联测试。

测试调用同一文件中的辅助函数或 fixture 返回的回调时，只有调用能到达断言才计为可见检查。名为 `assert_valid` 的空函数和没有断言的递归环都不提供检查。

`ergora review compaction-index` 按 `changed_python_files` 和 `non_python_changed_files` 分列变更数。重命名任一端为 Python 文件时计入前者。没有 Python 变更时跳过仓库扫描。否则按 `language_scope: python-only` 分析候选提交，分别限制基线和候选源码总量为 128 MiB，单文件上限为 1 MiB。查看 `limitations` 中按原因汇总的跳过数量和路径样例，以及 `stats.skipped_python_files` 中的总数。基线无法分析时标为 `unknown_base`。遗漏的文件可能含有调用者，删除候选符号前需单独核对。

`symbols` 中的 `caller_count` 统计可分析源码中不同调用文件的总数。`test_caller_count` 和 `external_caller_count` 分别统计测试和分片外的调用文件，二者可能重叠。`callers` 与 `test_callers` 合计最多展示三个路径，`callers_truncated` 标记是否有省略。`cross_slice_callers` 与 `dynamic_entrypoint_warnings` 通过从零开始的 `symbol_index` 指向 `symbols`。跨分片的 `caller_files` 最多展示三个路径，单独标记截断。

索引在受影响的包中报告涉及变更文件的克隆组。每个 `clone_clusters` 条目只记录一个 `scope`。`prod` 表示全部来自非测试文件，`test_only` 表示全部来自测试文件，`mixed` 表示两类都有。未变更的同组文件也参与分类。测试文件仍排除在 `dead_candidates` 之外。

运行 `ergora review compaction-index --repo PROJECT_DIR --base BASE_OID --head HEAD --out review-index`。在 `compaction-index.json` 中优先核对 `added_in_diff` 和 `orphaned_by_diff`。后者在变更或删除的文件里失去了最后可见的生产引用。单独核对 `modified_in_diff`，避免顺带改写 `preexisting_base`。按短名称匹配的结果需要人工确认，尤其是 `generic_name_collision`、重写方法和 `dynamic_test_only` 钩子。

索引根据 Git 差异块计算 `test_hygiene`，包括未捕获异常信息的 raises、包含至少三条语句的 raises 块和 `not hasattr`，并汇总变更测试文件中的同名替身类。`near_clone_clusters` 在变更的 Python 文件中匹配 80 个归一化 token 的窗口，最多分析 200 万个 token，列出 256 组、每组 32 个位置。请检查 `near_clones_truncated`。新字段的 `zero_config_activation` 表示在 Python 配置或配方路径中未发现非默认设置。读取和同名透传均计入引用。这些提示无法证明运行时行为。

## 跨分片审查

假设计划包含两个分片。保存计划回执中的 `plan_sha256`，交接时通过独立渠道核对。无论是否使用 `--emit-slices`，都可以从同一计划准备材料包。

```bash
ergora review prepare PROJECT_DIR --from-plan review-plan --slice s0001 \
  --requirements request.md --directory packet-1 > receipt-1.json
ergora review prepare PROJECT_DIR --from-plan review-plan --slice s0002 \
  --requirements request.md --directory packet-2 > receipt-2.json
```

`--from-plan` 和 `--slice` 必须一起使用。命令核对 `plan.sha256`、变更清单、接口索引和已导出的分片文件，并从本地 Git 提交复现分区。可额外指定 `--repository-id`、`--base`、`--head` 或 `--comparison` 核对身份。默认每次准备都会重新执行整个差异的静态分析。批量准备时，可传入独立保存的原始回执摘要 `--plan-sha256 PLAN_SHA256` 复用分析。命令仍会核对本地 Git 变更清单和所选补丁。

每个包只把所选分片的文件和补丁算作主变更。显式上下文和祖先指令仍受材料包原有限制。若 Git 属性隐藏了 UTF-8 文本差异，材料包提供可读的文本补丁并记录 `text_diff_sha256`，同时保留原计划的 `patch_sha256`。

`packet.json` 的只读 `slice` 元数据包含各分片的路径、跨分片依赖和签名变更。两类样例各限约 16 KiB，`omitted` 记录省略数。`preflight.aggregate` 保留整个差异的增删行数、分类、Python 覆盖和敏感路径统计。`import-preflight` 导入的检查报告仍单独绑定原材料包。只在读取权限允许时向审查者提供共享索引。

逐片[汇总工程审查](invoke-and-aggregate.md#汇总完整的多分支审查)，将 JSON 保存为 `report-1.json` 和 `report-2.json`。所有工程审查分支均完成后，`report` 才会导出 `slice_result`，其中的 `boundary_notes` 收录各分支的限制。下面用 `jq` 提取结果。

```bash
jq -e '.slice_result' report-1.json > result-1.json
jq -e '.slice_result' report-2.json > result-2.json
ergora review bundle-slices --plan review-plan --slice-result result-1.json \
  --slice-result result-2.json --output audit
```

也可以复制准备回执中的 `slice_binding` 对象，在同一层添加工程审查格式的 `findings` 数组和字符串数组 `boundary_notes`。两者均可为空。每片最多提交一份结果，各片的材料包摘要必须唯一。单个结果最多 10 MB，合计最多 128 MiB。命令核对计划、三个提交 ID、分片和补丁摘要，保留材料包和结果摘要。请另行核对原始回执和审查者身份。

`bundle.sha256` 是规范化 `bundle.json` 的字节摘要。`bundle.md` 提供简报。完全相同的发现和边界备注会合并并列出来源分片。`coverage.missing` 列出缺失分片，`complete` 仅说明是否收齐结果，不授予批准权限。打包过程不调用模型。向独立审查者提供两份文件及获准读取的提交历史。使用 [evidence-report](evidence-reports.md) 时可附加 `--leaf-skill root/author=ergora-subsystem-audit`，检查跨模块契约、生命周期和跨提交迁移。

## 离线校验与读取

将整个材料目录复制到另一台已安装 Ergora 的机器上，无需源仓库、Git 命令、模型服务或控制状态，即可运行以下命令：

```bash
ergora review inspect ./reviews/candidate-01 --sha256 PACKET_SHA256
ergora review inspect ./reviews/candidate-01 --full --sha256 PACKET_SHA256 > ./review-material.json
```

两种视图都会校验完整目录。本地包仅含 `packet.json`，外部来源包包含 `source.json` 和 `material/`。混合布局会被拒绝。用 `--sha256` 指定最外层文件的摘要。

`inspect` 输出提交身份、文件数量、显式上下文与覆盖边界。加上 `--full` 可输出相同的摘要哈希与完整材料包。应用的 JSON Schema 为 `data/schemas/local-review-packet.json`。文本和 Git blob 采用内容寻址，不重复存储相同内容；`source` 中的 `base / diff_base / head` 通过 `git_object` 引用完整的 `blobs` 表。`requirements`、每份 `evidence`、diff 以及每个 blob 都保留 SHA256 值；blob 还会校验该仓库对象格式对应的 Git ID。

校验会检查内容摘要、来源引用，以及变更清单与所选前后文件之间的一致性。它能证明收到的字节在内部是一致的；结合独立获得的整包摘要，还能确认这是同一个材料包。但它不能证明仓库来源、提交祖先关系、采集者身份、未遗漏任何仓库路径，或已选全所有调用方。diff 正文摘要能检测未同步更新摘要的字节改动；该命令不会离线重放 Git diff，也不会用正文摘要来证明 diff 与树成员的实际对应关系。相同的提交标签必须拥有相同的文件表，但提交内的源路径成员资格仍由原始采集与独立整包摘要绑定。没有独立摘要的内部自洽文件可以被重新构造，不能用于认证来源。

## 采集外部 PR / MR

将显式的来源绑定保存为 `tracker.json`，以下为 GitHub 配置示例。对于 GitLab，使用 `"tool": "gitlab"` 和完整的 namespace/project；自托管实例可通过可选的 `api_url` 指向 `https://host/api/v4`。`token_env` 仅填写运行环境中已存在的凭据环境变量名；公开来源可以省略。凭据不会写入材料中。

```json
{"tool": "github", "project": "org/project", "token_env": "GITHUB_TOKEN"}
```

```bash
ergora review collect /path/to/project \
  --binding ./tracker.json --number 42 \
  --requirements ./request.md \
  --context src/caller.py --context config/training.toml \
  --evidence ./candidate-check.txt \
  --directory ./reviews/pr-42-observation-01 > ./source-receipt.json

ergora review inspect ./reviews/pr-42-observation-01 --sha256 SOURCE_SHA256
ergora review inspect ./reviews/pr-42-observation-01 --full \
  --sha256 SOURCE_SHA256 > ./complete-review-source.json
```

`--number` 是该 GitHub 仓库中的 PR 编号或该 GitLab 项目中的 MR iid。采集会向平台发起两次 GET 请求（仓库元数据以及选中的 PR / MR），保存规范化后的原生观察结果、完整正文、真实原生 ID、原始响应摘要与观察时间。它不会搜索列表、查询当前分支、读取平台 diff 或全部评论，也不会自动拉取 CI 日志。源码仍来自已包含所需对象的本地 Git 仓库；同名工作区不能替代完整对象。如果缺少对象，操作者必须先显式获取后再重新采集。

GitHub 使用响应中的 base / head SHA 计算唯一 merge-base；初始版本拒绝已合并的 GitHub PR，因为当前 base 无法可靠地还原合并前的历史比较基准。GitLab 使用 `diff_refs.start_sha` 作为目标提交，检查其 head 与原始 `sha` 一致，且本地唯一 merge-base 等于 `diff_refs.base_sha`。缺少 `diff_refs` 或观察不一致时直接拒绝，不自动重试，也不拼接不同时间观察到的字段。初始版本在两个平台上均仅支持同仓库端点；来自 fork 或源仓库已删除的情况会显式失败。

目标目录包含 `source.json` 和 `material/packet.json`。回执字段 `source_sha256` 是来源信封（source envelope）的字节摘要；信封通过 `packet_sha256` 固定原始本地材料包。`inspect --full` 会校验这两层摘要、来源、原生仓库 ID、请求地址以及精确比较关系，并返回完整的两层数据。本地材料包的 repository id 为 `native-repository-sha256:` 后接包含来源与原生仓库身份的规范 JSON 的 SHA256；完整身份保留在来源信封中。合法的长平台地址与项目路径不会被截断，归属关系也不会从本地 remote 推断。你还可以单独使用 `ergora review inspect` 读取 `material` 子目录，并提供回执中的 `packet_sha256`。

新的 head 或需求应使用新目录；旧观察保持不变。共享时请提供整个来源目录以及独立获取的 `source_sha256`；读取不需要 Git、凭据、网络、State 或 SDK。来源元数据与 PR / MR 是顺序观察的结果，并非跨请求的原子快照。缺失本地对象、来源容量上限与不支持的文件类型规则同上；完整来源信封另有独立的 2,000,000B 上限。来源 GET 响应摘要是采集时的观察回执；材料包不存储全部原始 HTTP 响应，也不离线重新认证这些响应。离线一致性不能证明平台来源、当前 head、目标本地仓库的远端归属，或原始检查的真实性，也不具备任何正式候选或批准效力。

继续阅读：[调用并汇总冻结的审查者](invoke-and-aggregate.md) · [审查预训练与后训练代码](training.md)。
