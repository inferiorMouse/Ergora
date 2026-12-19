# 调用与检查冻结的工作流叶

[English](../../../definitions/workflows/leaf-calls.md) · 简体中文 · [文档目录](../../../README.zh-CN.md)

## 准备完整的单叶输入

使用精确实例路径准备可独立核验的输入包。请先完成 [kernel-delivery 依赖导入](compose.md#运行示例)。从包含[示例授权文件](../../../../examples/composition/preview-grant.json)的源码 checkout 运行以下命令，或将其替换为你明确审阅过的授权文件。创建 UTF-8 任务文件 `review-task.txt` 后执行：

```bash
ergora workflow plumbing prepare kernel-delivery 1.0.0 root/review/structure/review --grant examples/composition/preview-grant.json --task review-task.txt --directory ./prepared-review --max-prompt-bytes 30000
ergora workflow plumbing verify-input ./prepared-review
ergora workflow plumbing verify-input ./prepared-review --material
```

准备步骤仍会校验当前 Agent 准入，但既不调用模型，也不执行前驱/端口或批准工作流。任务由操作员显式提供；例如向审查者交付执行结果时，操作员须自行提供对应任务材料，不得将该输入包当作已验证的自动数据流。

输入包包含 `request.json`、完整 `composition.json`、原始 `task.txt`、完整 `prompt.txt` 以及 `assets/` 下全部精确引用包。Skill 目录的脚本与附件一并保存；完整资源正文仍按 root → leaf 顺序加载。`verify-input --material` 会重新编译包内静态组合并校验完整用户 prompt，即使删除源 State 仍可使用，也不依赖当前后端目录。核验不执行 Skill 或后端。

`max-prompt-bytes` 必须为 1–1,000,000，按完整用户 prompt 的 UTF-8 字节计数，超限直接拒绝且不截断；它不证明模型 token 容量或后端额外系统提示的余量。完整输入包上限为 10 MB、500 文件、1,000 目录和 48 层深度，并在复制过程中同步校验，失败不发布半成品。只能保存到不可变定义库之外的新目录。原子无覆盖发布支持 Linux（需 `renameat2`）与 Windows，不支持时显式失败。核验前后会校验整树一致性；操作员应保持输入目录稳定，此检查不隔离同用户进程。输入摘要覆盖任务、组合、prompt 与全部资产，仅证明内容一致，不认证作者或授予执行权。跨平台可执行位与同平台字节保留限制与定义包一致。

输入元数据使用 [composition-input v1](../../../../src/ergora/data/schemas/composition-input.json)，包内保留所引用 Agent v1 与 Workflow v1 的原始格式。实际调用须通过下方独立入口再次准入。

## 调用准备好的叶

先完成[项目登记](../../projects/registration.md)并安装认证所选 [Agent CLI](../../agents/configuration.md#安装与认证-agent-cli)。`prepared-review` 即上一步准备的完整输入包：

```bash
ergora workflow plumbing run-input my-project ./prepared-review
ergora workflow plumbing run-input my-project ./prepared-review --backend codex --backend-reason "Selected Codex for this call" --codex-config /PATH/TO/codex.toml --inactivity-timeout 900
ergora workflow plumbing run-input my-project ./prepared-review --backend claude-code
ergora workflow plumbing agent runs my-project
ergora workflow plumbing agent output my-project RUN_ID
```

精确叶定义提供默认后端；`--backend` 与 `--model` 仅覆盖本次调用。切换后端时须重新选择模型，切勿沿用另一后端的模型名。执行与审查应优先选用不同后端；当 Claude 不可用时，显式选择 Codex/ChatGPT 并通过 `--backend-reason` 记录原因。失败不会暗中切换后端重试。退出码 0 表示成功，1 表示模型失败、超时、启动配置或结构错误，2 表示输入包或模式准入错误。

即使省略 `--timeout`，独立叶节点的总时限仍为 86,400 秒。固定推理强度下，若两个超时参数都省略，还会单独采用 1,200 秒的默认空闲时限。绑定到 `gpt-6.3-astra` 的 Codex 叶节点可用 `--effort persistent` 将默认空闲时限延长至本次调用的实际截止时间。显式指定的空闲时限仍然生效。是否保存原生会话可以单独选择。启动后，新的标准输出、标准错误输出以及受支持 SDK 的新进度事件或心跳均会重置计时。用 `--inactivity-timeout` 调整无活动时限。显式设置的 `--timeout` 从准入和准备开始前计算总耗时。两个参数同时设置时，先达到的时限结束调用。每个参数可设为 1–86,400 秒。无活动超时在原 Run 中记录为 `timeout_reason: "inactivity"`。

也可以在精确叶定义中配置 [DeepSeek Harness 只读叶后端](../../agents/deepseek-harness.md#deepseek-harness-只读叶后端)，保留完整解释器、模型、API 服务与凭据变量引用，避免仅用不完整的 `--backend` 覆盖。它支持 `text-only` 和 `task-mcp`。原生工作区执行、正式任务恢复与持久会话仍不受该后端支持。持久项目会话遵循[项目原生开发会话合同](../../agents/deepseek-harness.md#项目原生开发会话)。

省略 `--mode` 时，如果主机、SDK 和所选后端支持，则优先使用 `task-mcp`。回退到 `text-only` 时，准入报告会给出原因。必需的冻结资料和显式模式必须通过准入。独立图与盲提案仍使用 `text-only`。

在 `text-only` 模式下，完整祖先指令、上下文、Skill 的 `SKILL.md` 正文与原始任务进入模型；Skill 附件虽保留在快照中，但本模式不提供文件/命令/Web/MCP 工具，无法按路径读取其他材料或编辑项目。审查时请将候选代码及必要证据放入任务正文。请求 write、shell 或工具 network 权限的叶会在调用前被拒绝（例如示例实现叶无法通过此模式运行）。原生结构化响应或交互工具可能保留。

`text-only` 运行使用全新空工作目录、原生 CLI 规则/工具禁用选项与独立会话。这些限制约束模型可用工具，但不提供操作系统或网络隔离，也不隔离用户进程或模型服务本身的通信。缺少必要选项的后端会显式失败。Codex 受限调用始终传入 `--ignore-user-config`，使用自定义 `model_provider` 的环境必须通过 `--codex-config` 显式提供推理路由：仅消费模型、provider、推理强度、`model_context_window`、服务层级及 provider 传输字段（含 `base_url`、`wire_api`、`supports_websockets` 与凭据环境变量引用），其中的工具、MCP、Skill、审批与 sandbox 设置不会覆盖此模式。使用 Codex 原生登录时可省略该文件；Claude 使用原生认证或对应环境变量。勿将密钥写入定义或任务正文。

每次运行会在 State 的 `runs/` 下保存经完整核验的输入副本、完整 prompt、实际 argv、stdout/stderr 及结构化结果，复用既有 Agent 运行列表/输出与完整备份。记录绑定输入摘要、项目修订、请求/实际绑定及覆盖原因。运行列表仅包含资源身份与来源；如需查看完整正文，可对返回的 `input_path` 运行 `ergora workflow plumbing verify-input --material`。读取返回的 `result` 文件可获得 `summary` 与 `artifacts.response`，审查者另提供 `approve`/`request-changes`。进程成功与审查批准需分别判断。

单叶调用的任务由操作员提供，图前驱与端口不会执行。原输入保持 `execution_authorized: false`，本次调用不创建正式候选或批准。正式串并行调度、候选与批准请使用[正式审查端口](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/zh-CN/definitions/workflows/contracts.md#正式只读审查的数据端口)与[专长写者合同](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/zh-CN/definitions/workflows/contracts.md#专长写者与原工作单元)。

## 按精确 ID 读取原组合运行

`ergora workflow plumbing agent runs` 仅列出最近 100 条记录，`ergora workflow plumbing agent output` 提供有界 stdout/stderr。要获取原组合运行的完整输入与结构化结果，使用精确 ID：

```bash
ergora workflow plumbing graph leaf my-project RUN_ID > ./original-run.json
ergora --home /path/to/control-directory workflow plumbing graph leaf my-project RUN_ID \
  --max-result-bytes 16777216 > ./original-run.json
```

该命令按项目与 ID 读取原记录，并从当前控制目录下原 `runs/` 槽位读取完整输入、调用 prompt 与结果，无需源仓库、后端程序、认证或网络。复制完整控制目录后，历史元数据中的绝对路径保持不变，读取则会定位到新控制目录下的原槽位；切勿只复制数据库而丢弃运行文件。普通旧版 `ergora workflow plumbing agent run` 继续使用 `ergora workflow plumbing agent output`，该完整读取器面向 `ergora workflow plumbing run-input` 等原组合运行。

返回的 `run` 保留原状态与实际后端/原因。`input.available` 对照原摘要/请求/prompt 身份核验完整输入；`prompt.available` 独立核验原调用 prompt 的 SHA 与字节数。当输入同样可核验时，逐字节比对冻结 prompt 并设置 `prompt.input_compared: true`；输入不可核验时该字段为 false，但不妨碍保留仍与原记录匹配的调用 prompt 身份。`result.available` 核验完整原结果 SHA 并读取其 JSON，将完整正文置于 `result.document` 而不截断为 stdout 预览。默认结果容量为 8,388,608B，超限显式报告不可核验，可用更大的正整数容量重读；原保存内容不变。

对于 Linux/WSL2 上已回收的纯文本图叶，`process_start` 可报告历史直接子进程的 PID、启动 ticks 与 boot ID。读取器对照原运行、项目修订、实例、冻结预览、已保存输入与调用 prompt 核验该回执；证据不可用时查看 `process_start.state`。该进程身份描述的是原始启动。

每项缺失、身份不匹配或超限均记录对应的 `error`，其他可核验材料与原运行状态保持可见。观察读取成功时命令返回 0；脚本必须检查各项 `available` 与 `run.status`，不能将退出码 0 当作审查完成。读取器既不重跑当前后端/schema 准入，也不把历史结果升格为正式批准；下游报告须按可信审查者合同解读意见。

原调用 prompt 来自各后端共享存储的 `protocol/prompt.txt`。实际传输可能通过 stdin 或后端请求文件，因此该观察不能证明所有后端都经由 stdin 交付。读取原原生历史见[Agent 后端指南](../../agents/backends.md)。遇失败或未知结果应先保留并对账，切勿自动重发模型调用。

## 调用前查看能力与权限

在实际调用模型前，先对同一输入、后端与模式执行准入检查：

```bash
ergora workflow plumbing check-input my-project ./prepared-review
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp --backend codex
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp --backend codex --codex-config /PATH/TO/codex.toml
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp --backend claude-code --backend-reason "Independent review backend"
```

该命令与 `run-input` 共用当前准入逻辑。结果中的 `policy.permission_ceilings` 列出从所供授权经根到叶的完整结构权限链，`requested_permissions` 为叶请求，`context.resources` 保留全部祖先与自身资源来源。读取路径表示权限上限，列出 workspace 不会自动提供项目文件工具。完整内联材料与固定附件的支持分别展示，`text-only` 不会宣称附件可读。

`policy.capabilities` 将支持级别分为 `enforced`（可信 CLI 或任务 URI 服务实现的机制）、`advisory`（无强制保证的请求/提示）和 `unsupported`（无对应能力）。Codex 实际发送只读请求但不宣称宿主机隔离；Claude 禁用原生工具但不额外请求操作系统沙箱。任务 MCP 为冻结材料提供 `list` 和 `read`，挂载外部制品时增加 `query`，挂载仓库视图时增加 `grep`，挂载仓库、评审包或外部上下文文件时提供 `outline`。原生回执核对实际挂载的完整工具清单。实时工作区访问、写入、shell、工具网络 origin 与外部 MCP 仍不支持。基础设施推理 HTTP、stdio 进程及日志/状态写入依然存在。

这是一份实现合同与当前准入报告，不启动服务或模型、不创建运行，也不检查 CLI 版本或认证。对 Codex 调用，`check-input` 准入报告附带 `inference_routing`，记录本次是否显式传入 `--codex-config` 或默认受 `--ignore-user-config` 约束，展示经脱敏的 provider/传输元数据（不含密钥值），并在省略 `--codex-config` 时仅做只读预检提示宿主 Codex 配置中的 `model_provider` 而绝不暗中加载。`run-input` 原回执记录配置来源、是否检测到宿主配置以及是否忽略该配置。本机配置路径、provider URL 和凭据状态不写入回执。使用 Codex 的 `--codex-config` 时，检查与运行共用推理字段解析与校验；不可读文件、无效 TOML、非法 provider 表、非法凭据环境变量名或无法编码字段会在创建运行前被拒绝。它不验证 provider 接受度、模型可用性或容量；Claude 忽略该 Codex 专用参数。`task-mcp` 仅检查 Linux 与顶层 SDK 存在性，实际 SDK 兼容性与连接在运行期预检。检查通过不构成正式批准，`formal_execution_authorized` 保持 false。实际执行会重新执行准入并保存同结构 `policy`，不会将先前检查当作授权令牌。

每次调用（包括重试）的首条消息都带有本次可用的 `effective_leaf_seconds` 和 `deadline_utc`。当剩余时间同时不超过本次时长的 20% 和 180 秒时，任务 MCP 发送一次仅含 `remaining_seconds` 和 `deadline_utc` 的通知。免握手客户端在下一次工具调用的 `_meta` 中接收。客户端决定是否显示通知。时钟信息不写入冻结输入。

## 通过任务 MCP 读取固定附件

在 Linux/WSL2 上，于运行 Ergora 的同一 Python 环境中安装可选依赖。在仓库根目录运行：

```bash
python -m pip install '.[task-mcp]'
ergora workflow plumbing run-input my-project ./prepared-review --mode task-mcp --backend codex --codex-config /PATH/TO/codex.toml
ergora workflow plumbing run-input my-project ./prepared-review --mode task-mcp --backend claude-code
```

此模式保留祖先指令、上下文与 Skill 说明的完整内联交付，并额外向模型提供 `ergora_task` 服务的 `list` 与 `read` 工具。先用 `list` 查看虚拟 URI，再用 `read` 读取本叶及全部结构祖先声明的材料与 Skill 附件。普通正文仅开放已声明文件，Skill 开放其完整的冻结目录。兄弟模板、未声明邻近文件、整个输入资产库与实时项目文件均不可访问。材料不作为程序执行；write、shell 与任意网络 origin 请求仍在调用前被拒绝。

允许搜索的非审查节点须在 `permissions.network` 中单独声明 `["web_search"]`，且每层权限上限都须允许。该工具仅在 `task-mcp` 或 `workspace-task-mcp` 下提供。审查、审计、验证、反事实检查、测量评审与盲提案节点始终离线。只查询通用公开信息，禁止提交私有代码、内部主机名或凭据。返回的最多五条摘要均为不可信外部材料。工具不会访问结果链接。

宿主按顺序选择首个配置完整的提供方，依次检查 `SERPER_API_KEY`、`GOOGLE_CSE_API_KEY` 与 `GOOGLE_CSE_CX` 组合、`TAVILY_API_KEY`、公开的 `SEARXNG_URL`。未配置时，`source` 可选 `github`（默认，搜索仓库）、`issues`、`pypi`（精确包名）、`arxiv`、`wikipedia` 或 `duckduckgo`（即时答案）。

每次调用冻结一份[任务 MCP 范围声明](../../../../src/ergora/data/schemas/task-mcp-scope.json)。独立快照使用 v1，共享附件清单使用 v2。冻结附件最多 500 个文件，共 10,000,000 字节。内联范围序列化后上限为 16,000,000 字节，外部制品描述符另有 262,144 字节额度，仓库视图描述符另有 2,097,152 字节额度。服务解析获准的 URI，读取文件分页时重新打开经核验的文件。Linux 上的固定资源读取在每一层级使用不跟随链接的文件描述符，拒绝符号链接、硬链接与特殊文件。Windows 上此模式目前给出 Linux/WSL2 提示，既有 Windows 功能保持可用。

`list(path="",offset=0,max_entries=100)` 分页返回授权 URI（每页条目元数据最多约 64 KiB）及 `inlined_in_prompt` 布尔标记（`true` 表示已在 `prompt.txt` 原文内联的 instructions、context 与 `SKILL.md`，`false` 表示附加 Skill 附件）；`read(path,offset=0,max_bytes=65536)` 按字节分页读取。响应包含文件大小、SHA256 与 `next_offset`；可解码块使用 UTF-8，二进制块或跨编码边界切分显式使用 base64。须按 `next_offset` 读完全部内容，不能将单次工具响应当作整个目录或文件，并使单叶任务正文范围与 `reasoning_effort` 与 `--timeout` 预算相匹配。范围声明还可按后端固定序列化响应上限（`max_response_bytes`，例如 `antigravity-cli` 上为 9,216 字节并在回执核验时交叉校验原生读取输出摘要）；`read` 除规范 URI 外还接受精确的范围局部选择器（如 `operator-evidence/0001`）。

若已授权冻结仓库，可用 `list(path="repo/src/")` 查看目录。同一仓库的多条文件记录共享顶层 `kind` 和 `commit`，可用 `compact=false` 逐条获取。先用 `outline(path="repo/src/app.py")` 查询声明及行号，再用 `read(path="repo/src/app.py", symbol="Worker.run")` 读取原文。名称不唯一时使用完整限定名或行范围。也可用 `outline` 查看授权的 `packet/`、`context/` 文件。读取 Python 符号时，翻页要保留 `symbol`，并使用 `next_line` 或 `next_offset`。大纲按 `next_offset` 翻页，词法回退只定位声明行。大纲不计入交付，读取只按实际返回字节计数。

Python 使用内置 AST。对不超过 256 KiB 的 Rust、C++、CUDA、TypeScript、JavaScript 和 Go 文件，主机可通过标准输入把授权字节传给 `ast-grep outline`。CUDA 使用 C++ 语法。工具缺失或解析失败时，`parser` 显示 `lexical`。

用 `grep(literal="compute", path="repo/src", path_glob="src/*.rs")` 缩小搜索范围。`path_glob` 对仓库相对路径使用区分大小写的 fnmatch 匹配，最多 256 个字符，`*` 可跨越目录分隔符。每次翻页保留全部筛选条件并传入 `cursor=next_cursor`。偏移量以字节计，匹配允许重叠。

### 核验附件完整读取

当任务要求逐层完整检查时，在任务文件中显式要求：分页列出全部 URI，再将每个文件从偏移 0 读到 `next_offset:null`，涵盖所有祖先 instructions/context、每个 Skill 的 `SKILL.md` 及全部引用附件。若 UTF-8 窗口切开多字节字符而返回 base64，可在同一偏移处缩小 `max_bytes` 重读，再沿成功文本页继续推进。真正的二进制附件按完整 base64 字节处理而不执行。空目录留在完整包中但不会成为可读文件；未声明的普通附件不会自动进入任务 scope。

执行成功和最终 `approve` 都不能证明附件已读全。应比对冻结输入、`task_mcp.scope` 的 URI/大小/SHA/来源，以及本次调用原生事件中的实际 `list`/`read` 回复；每个文件的成功页应连续覆盖原始字节，并保留失败或重复窗口。scope 记录的是可用材料，原生读取记录才表明模型本次实际请求了哪些字节。输入包在源库移动后仍可使用；应先核验并保留源库与完整输入包，避免误删唯一副本。

MCP 配置仅为本次调用生成。Codex 仅选用该服务冻结的只读工具集，原生 MCP 资源发现/响应或交互入口可能保留；服务不注册额外 resources/templates/prompts。Claude 使用 `--bare --restricted`、空原生工具与严格显式 MCP；bare 模式仅使用受支持的 API 环境变量认证，不读取常规 OAuth 或系统钥匙串凭据。需要 OAuth 登录的用户可继续使用 `text-only`，或为此模式配置后端支持的 API 环境变量；凭据无需写入定义、scope 或对话。不同后端不会自动共享模型名或认证。

运行记录的 `task_mcp` 包含冻结 scope 身份、预检结果与本次原生连接回执。预检与原生回执分开记录；后者要求该 scope 发生实际 SDK 成功的 `tools/list` 且返回工具与冻结授权清单完全一致（基础为 `list`/`read`，仅在挂载对应授权时包含 `query` 和/或 `grep` 和 `outline`）。旧握手与新版无握手请求分别记录实际协议与 `handshake_observed`。即使模型最终返回有效 JSON，缺少真实服务回执仍会使运行失败。scope 与回执随完整 State 备份保留，运行列表仅保留摘要；这不提供操作系统隔离，也不扩大模板或项目授权。

执行过程还会检查本次原生后端已报告的任务 MCP 传输错误：即便模型随后重连并返回有效结果，本次运行仍记为 failed 并保留原始 stdout。未知资源或无效 URI 等服务端领域拒绝允许模型修正并继续，不等同于连接失效。此模式下 Claude 保存原始 stream-json 事件并提取最终结构化结果，普通原生/text-only 输出处理不变。该检查不提供持续心跳，无法检测无后续调用且无原生错误事件的静默断连。

继续阅读：[选择与调用 Agent 后端](../../agents/backends.md) · [继承资源、权限与静态预算](permissions.md)。

附件定位符 `control:<relative-path>` 相对于原生运行所在的控制目录解析，`snapshot:.` 指向快照所在目录。复制完整目录树后，可在新位置重新读取冻结附件。读取时仍核验清单与叶节点授权。旧绝对定位符按记录的原路径解析。

### 查询已声明的外部制品

调用 `ergora.agents.mcp.scope.freeze` 时，可通过 `external_artifacts` 将虚拟 URI 映射到 `handle`、`grant_root` 和 `block_table_dir`。已登记本地制品的两个目录均使用绝对路径。冻结范围可独立容纳 32 个外部条目及 256 KiB 的描述信息。存在外部条目时，服务会公布额外的 `query` 工具。工具调用使用返回的 URI。`list` 提供内容身份、媒体类型和索引可用状态。`read` 对每次读取的分页进行校验，每页最多 64 KiB。登记外部制品时，分块大小最多为 16 MiB。

连接此显式挂载范围的 SDK 客户端可以向 `query` 提交以下参数对象。直接运行已准备叶节点的命令行授予 `list` 和 `read`。普通文本和 Markdown 附件直接用 `read(path=...)` 读取。仅当 `list` 将目标列为 `external_artifact` 且格式适配 `sqlite_ro` 或 `structured_filter` 时才使用 `query`。

```json
{"uri":"external/profile","adapter":"sqlite_ro","query":"SELECT name, duration FROM kernels WHERE duration > ? ORDER BY duration DESC","params":[10],"max_rows":5}
```

SQLite 接受单条只读语句、按位置或名称绑定的参数，以及表和索引的元数据查询。服务将数据库流式复制到私有临时目录，校验内容及分块摘要后以只读方式打开副本。需预留与所选数据库等大的临时空间。存在兼容的派生索引时默认选择该索引。可通过 `target` 显式指定 `raw` 或 `derived_index`。查询派生索引时会核对记录的父制品摘要，并校验实际使用的索引字节。

`structured_filter` 接受查询对象。`{"mode":"lines","start_line":20,"max_matches":5}` 从编号 20 的行起最多返回五行，行号从零开始。`regex` 接受最多 512 字节的 UTF-8 模式 `pattern`。`ndjson_filter` 支持形如 `{"key":"duration","op":"gte","value":10}` 的过滤条件，可用 `fields` 指定输出字段，用数值字段 `order_by` 降序选取匹配项。支持 `eq`、字符串 `contains`、`gt`、`gte`、`lt` 和 `lte` 比较。每行最多 64 KiB。扫描开始时验证分块摘要表，复用该表来校验每次读取，并在返回结果前再次核验原表。超过 64 KiB 的摘要表使用临时存储。`match_count` 表示实际交付的条数，`truncated` 表示还有匹配数据。

任务 MCP 服务限制每次冻结调用的累计查询尝试次数（`23acff67` 版本为 32 次）。查询工作进程的默认上限为 200 行、65,536 字节规范化结果和十秒。结构化查询显式提供 `max_matches` 并省略 `max_rows` 时最多可选 1,000 行。工作进程上限为 1,000 行、65,536 字节和 30 秒。DeepSeek 的 SDK 工具请求在 15 秒后超时。查询和绑定参数的规范化 JSON 合计上限为 64 KiB。工作进程的完整响应也有 64 KiB 上限，收集行或匹配项前会先为 JSON 封装和回执预留空间。回执通过摘要绑定制品、所选目标、适配器、查询、参数和结果。可使用 `ergora.identity.canonical_sha256(result)` 复算输出摘要。审计记录保存查询回执以及每个实际交付分页的摘要。
