# 选择与调用 Agent 后端

[English](../../agents/backends.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

用 `ergora project role-bindings PROJECT` 检查项目角色矩阵，为叶节点选择受支持的后端，再用 `ergora doctor --project PROJECT` 查看配置。身份验证与实际成功的 Agent 运行分别需要证据。[Agent 配置](configuration.md)

## 项目选择与独立调用

通过控制台“工具绑定”为每个角色选择工具（既可使用顶部的“角色后端与模型路由矩阵”按模板批量切换，也可点各角色卡片单独配置），也可以使用 JSON。`POST /api/projects/{project_id}/role-bindings/preview` 在零写入下计算确定性 `preview_sha256`。控制台批量确认提交该 `preview_sha256` 和期望项目 `revision`。HTTP `PUT /api/projects/{project_id}/role-bindings` 要求传入两项，并在写入前校验。对 schema 声明了 `model` 字段的后端，绑定在 `model_catalog` 建议之外完全支持任意自定义模型 ID，既不改写已冻结的运行中任务，也绝不静默切换模型：

```json
{"tool":"codex","model":"YOUR_MODEL_ID"}
```

```bash
ergora project show my-project --raw
ergora project bind my-project planner --binding planner.json --revision CURRENT_REVISION
ergora workflow plumbing agent run my-project planner --prompt plan-request.md --template repository-governance
ergora workflow plumbing agent runs my-project
ergora workflow plumbing agent output my-project RUN_ID
```

![多提供商角色与模型路由预览及原子应用终端演示](../../assets/demos/role-model-routing.svg)

`--template` 要求该角色的真实结构化产物；不指定时保持普通文本调用。两者都不授予正式验收。Codex 默认使用角色对应的 CLI sandbox。若系统无法提供该 sandbox，仅在明确接受当前容器/用户边界后显式设置 `"sandbox":"current-container"`；不会自动降级。Claude Code 使用自己的认证，其审查/提案角色限制到 Read/Grep/Glob，并关闭会话持久化与额外 MCP 配置。Codex 仍为默认审查后端。

### 为每个 Agent 设置思考强度

Codex 的绑定可添加 `reasoning_effort`，Claude Code、Antigravity CLI 或 pi 的绑定可添加 `effort`。以下是两个绑定示例。

```json
{"tool":"codex","model":"YOUR_MODEL_ID","reasoning_effort":"high"}
```

```json
{"tool":"claude-code","model":"YOUR_MODEL_ID","effort":"medium"}
```

项目角色在“工具绑定”表单或 `project bind` 中设置；专长实例在各自的 `agent.json.backend` 或正式任务的 `composition.backend_overrides[实例路径].binding` 中设置。正式任务会冻结这份完整配置；修改项目绑定或发布新的 Agent 版本不会改写已有任务。并行审查分支可分别选择后端、模型和强度，沿原 DAG 与祖先并发配额调度。

Codex 的固定强度为 `low/medium/high/xhigh/max/ultra`。使用 `gpt-6.3-astra` 时，可在对应的 Codex 叶节点上显式选择 `persistent`。审查者不会从执行者或共享配置继承这个模式。是否保存原生会话可单独选择。

显式绑定优先于模型和强度的默认设置。TOML 文件中指定 `profile = "work"` 时，Ergora 会先解析 `[profiles.work]`，再检查提供方、模型和强度。原生调用直接传递选定的推理设置，CLI 无需再次读取文件内的 profile 选择器。受限调用忽略用户环境中的默认设置。使用自定义路由时，通过 `--codex-config` 提供所选提供方的配置表，凭据使用环境变量名。

Antigravity CLI 1.5.22 与 Claude Code 2.1.312 的帮助均列出 `low/medium/high/xhigh/max`，两者都通过原生 `--effort` 接收该值。Claude Code 2.1.312 也接受 `ultracode`，这是受模型和账户条件限制的工作流模式。省略字段时由原生 CLI 决定强度。Claude 的组织策略可以限制实际强度，JSON 模式的上限警告可能只出现在原生调试日志中。

参数说明见 [Codex 官方配置](https://developers.openai.com/codex/config-reference/)、[Claude CLI 参数](https://code.claude.com/docs/en/cli-reference#cli-flags) 和 [Claude 模型配置](https://code.claude.com/docs/en/model-config)。绑定校验会拒绝不支持的字段；已接受字段在模型端能否工作，仍需通过实际调用确认。

### 通过 pi 调用 Gemini

在服务的 PATH 中安装 [pi](https://pi.dev/)，在 pi 中用 `/login` 登录，或配置提供方的环境凭据。Ergora 直接调用 `pi`。绑定必须指定 `provider/model`，也可使用自定义模型。

```json
{"tool":"pi","model":"google-ai-ultra/gemini-4-neon","effort":"xhigh"}
```

在 `project bind-roles --set` 中，`reviewer=pi:provider/org/model:free:high` 选择 `provider/org/model:free`，强度为 `high`。如果模型 ID 本身以强度名结尾，可用 JSON 绑定消除歧义。

将已准备好的审查节点从 Antigravity 切换到 pi 时，先检查路由，再用相同选项调用 `run-input`。

```sh
ergora workflow plumbing check-input demo ./review-input --mode task-mcp \
  --backend pi --model google-ai-ultra/gemini-4-neon --effort xhigh \
  --allow-provider-switch --backend-reason "使用已配置的 pi 提供方"
```

原有的最低强度仍然生效。要求 `xhigh` 的节点不能使用 `high`。Ergora 将可选的 `effort` 传给 `--thinking`，并逐轮核对助手完成消息中的提供方、模型与指定强度。部分模型支持的档位有限，pi 自动改档时校验会失败。

每次调用时，Ergora 只从 `PI_CODING_AGENT_DIR`（默认 `~/.pi/agent`）复制已有的 `auth.json` 和 `models.json` 到私有临时目录，调用结束后删除该目录。pi 不会自动加载上下文文件、Skill 或用户扩展。结果 schema 随系统提示单独发送，用户消息保持原样。

`text-only` 和 `task-mcp` 使用空的临时工作目录，只有 `task-mcp` 暴露冻结的工具。针对 pi 1.10.0，Ergora 将单次工具响应限制为 20 KiB，并核验模型收到的读取内容。在 `native` 模式下，实施者使用 pi 的工作区工具，只读角色仅能使用 `read,grep,find,ls`，且禁用 MCP。pi 会在原生会话事件中记录工作区路径。需要分享证据时，请使用不含个人信息的仓库路径。pi 不支持 `workspace-task-mcp`。

### 当前配置证据与待交付能力

冻结绑定记录请求强度。原生参数记录 Ergora 发送的值，Codex 使用 `-c model_reasoning_effort=...`，Claude 和 Antigravity 使用 `--effort`，pi 使用 `--thinking`。只有原生 CLI 或服务报告的值才能认定为实际强度，否则保持未知。进程成功与结构化输出分别证明调用完成和结果结构。

Codex 保留原始结果 schema 用于本地校验。对于仅带 `minItems` 同级关键字的本地有界数组引用，后端可在单独的原生 schema 中展开完整数组定义并合并其下界约束，同时保留元素、上界、唯一性与对象约束。不安全的展开会在启动 CLI 前失败并给出 schema 位置和原因；无关 schema 保持既有行为。该转换不证明 provider 支持其余所有关键字或模型，provider 拒绝也不会触发重试或降级 schema。

目前仅实现显式 binding 值与既有默认设置；统一的 fixed/preset/planner/automatic 选择及其配置冻结合同仍是后续工作。现有工作流 preset 和原生 CLI profile 不实现调参 preset 或自动选择。模型/强度回退与扩大预算需要各自明确策略，不得暗中修改。Claude text-only 模式会添加 `--safe-mode`，按官方文档其原生行为会关闭 workflows，因此请求 `ultracode` 不能证明启用了 ultracode workflow。原生优先级/上限及实际应用分别核对，详见[为每个 Agent 设置思考强度](#为每个-agent-设置思考强度)。

DeepSeek 当前的 `context_window`/`max_tokens` 填充 SDK 模型注册表的容量描述，并非经验证的单请求 token 硬上限；仍保留原单次 wall-time、报告成本和续接语义，不将不同原生控制视为统一预算保证。

分派前检查所选后端支持的角色与模式，并随运行保留原项目修订。

### 用 Ergora 审查自己的仓库

可以将本仓库或其他代码库登记为审查项目，并为 reviewer 选择与实际作者不同的可用后端。例如将 `reviewer.json` 写为 `{"tool":"claude-code"}`，然后运行：

```bash
ergora project add self-review --repo /PATH/TO/REPOSITORY
ergora project show self-review --raw
ergora project bind self-review reviewer --binding reviewer.json --revision CURRENT_REVISION
ergora workflow plumbing agent run self-review reviewer --prompt review-request.md --template repository-governance --timeout 900
ergora workflow plumbing agent runs self-review
ergora workflow plumbing agent output self-review RUN_ID
```

在 `review-request.md` 中给出原始需求与精确候选 SHA；未提交工作另列完整差异、新文件及摘要。提供实际验证命令、结果和未验证范围，并指明只读检查边界。若需要专长说明，可从[定义库](../definitions/agents.md)用 `show --material` 取得正文并显式附入请求；此处不会自动加载定义或继承资源。后端保留各自登录与环境变量，不在请求中放入密钥。

允许所选后端实际具备的读取方式：Codex 通常通过只读 shell 命令检查源码，Claude 可使用 Read/Grep/Glob。不要在禁止所有命令的同时只列出另一后端的专有工具；也可附入新文件全文并核对输入摘要。切换后端后应重新确认材料可读性；因无法完成检查而产生的 request-changes 不是已确认的源码缺陷。

该模板要求 `review-report`、`handoff` 以及明确的 `approve/request-changes`。查看运行记录中的原始结构化结果与摘要，逐项处理每条发现。进程成功、结构合格和审查通过需分别核对。失败或超时不算通过；同后端回退须保留原因。单次独立调用不产生正式工作流批准或可信验收。

### 自定义命令

普通 `{"tool":"command","argv":["/path/to/program"]}` 继续接收纯 stdin 文本。正式阶段或 `--template` 调用要求：

```json
{
  "tool": "command",
  "argv": ["/path/to/agent-wrapper"],
  "protocol": "stage-json",
  "capabilities": ["repository-read", "plan-write"]
}
```

stdin 为 `{schema_version, role, prompt, result_schema}`；stdout 必须仅包含一个符合 `result_schema` 的 JSON 对象，诊断信息写入 stderr。schema 要求提供 summary 和所需 artifacts，审查角色还要求明确的 approve / request-changes。声明的能力列表须覆盖角色要求；它是兼容性声明，不证明工具质量或隔离性。命令按 argv 执行，模板中不嵌入命令。

### mini-swe-agent

```bash
bash scripts/install-agent.sh mini-swe-agent
```

固定源码和独立 venv 默认保存在 `~/.local/share/ergora-tools/mini-swe-agent/`。将其 Python 绝对路径填入实现角色绑定：

```json
{
  "tool": "mini-swe-agent",
  "python": "/YOUR_HOME/.local/share/ergora-tools/mini-swe-agent/.venv/bin/python",
  "model": "YOUR_PROVIDER/YOUR_MODEL",
  "step_limit": 30,
  "cost_limit": 3.0
}
```

认证由对应 provider 的环境变量提供。mini 支持实现角色，不承担只读独立审查。其驱动使用原生 LiteLLM tool-call 模型与一致的 Bash 工具说明并保留 trajectory；完成时将最终文本写入运行归档中的提交文件，再按提示命令将正文提交到同一结构验证。空 submission 判为失败。shell 动作保留在外层监控的进程组中并受整体任务时限约束；单个动作可能耗尽全部剩余时间。成本沿用上游报告值，单次 API 请求可能超出剩余预算，并非预付费消费硬上限。安装和 CPU SDK 检查不证明模型质量。

### Antigravity CLI 与 DeepSeek CLI

在 Linux/WSL2 上按官方指南安装并配置 [Antigravity CLI](https://antigravity.google/docs/cli/headless) 或 [DeepSeek Harness CLI](https://github.com/deepseek-ai/deepseek-harness/tree/master/apps/cli)。实现角色可绑定 `{"tool":"antigravity-cli"}` 或 `{"tool":"deepseek-cli"}`。若服务的 PATH 中找不到 `agy` 或 `dsh`，可通过 `executable` 指定绝对路径。

```bash
ergora project bind PROJECT implementer --binding implementer.json --revision CURRENT_REVISION
ergora doctor --project PROJECT --probe --timeout 5
ergora workflow plumbing agent run PROJECT implementer --prompt task.md --timeout 300
```

Antigravity 使用原生登录，可在绑定中设置可选的 `model` 和 `effort`。对于原生实现调用，Ergora 通过 `--sandbox` 请求终端沙箱，实际效果取决于 Linux namespace 支持与原生权限。无头模式可能拒绝需要审批的工具请求后仍返回成功答复，须以实际 Git diff 和测试结果确认实现是否完成。[Antigravity 无头模式权限](https://antigravity.google/docs/cli/headless) · [沙箱要求](https://antigravity.google/docs/sandbox/)

独立调用的 `text-only` 在隔离目录中安装 `PreToolUse` 拒绝钩子并传入仅本次会话生效的工具拒绝规则；`task-mcp` 则在 Linux Landlock 文件系统边界内仅开放 Ergora 的冻结只读 `ergora_task` 工具。适配器固定可执行文件，在隔离的空工作目录中运行，为每次调用设置独立 `HOME`、临时目录与只读认证副本，并审计原生工具事件。Landlock 不隔离宿主网络，CLI 仍会连接推理服务。[通过任务 MCP 读取固定附件](../definitions/workflows/leaf-calls.md#通过任务-mcp-读取固定附件)

Antigravity CLI 1.5.22 会在封装后的用户正文达到 192,000 个 UTF-8 字节时截断。Ergora 在 `text-only` 和 `task-mcp` 中将编译后的提示词限制为 190,000 字节，超限时报告实际大小。可以缩减可选上下文、通过 `task-mcp` 附件或冻结仓库视图按需读取大材料，或显式选择其他已获准的后端。由于 Antigravity CLI 还会将超过 10 KiB（10,240 字节）的 MCP 工具输出截断到不可读的临时文件，Ergora 为 `antigravity-cli` 的 `task-mcp` 范围将 `max_response_bytes` 固定为 9,216 个序列化字节，并在回执核验时交叉验证完整的原生读取交付摘要。

DeepSeek 使用原生配置的默认模型，通过 `headless` profile 和原生 `workspace-write` 预设运行。Ergora 从 stdin 提供任务，并用最终 CLI 叠加配置选择新会话与 JSON 输出。随附的 DeepSeek Harness CLI 0.2.2-rc.2 无头配置按启动环境变量、工作目录 `.env`、`DSH_HOME/.env` 的顺序解析 API key。使用 GUI 管理的密钥或登录状态需在原生配置中显式启用对应 provider。[DeepSeek 无头凭据](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.2/packages/bundle/headless/README.md#credentials)

两个适配器均在受信任工作区中执行单次原生实现请求；并发实现任务请各自使用独立 worktree。Ergora 核对工作目录、原生标识与成功完成状态，并在存在阶段 schema 时校验结构化结果。运行记录保留原始 stdout 和 stderr。`ergora doctor --project PROJECT --probe` 可检查可执行文件版本，并将认证报告为 `not_checked`。受限只读叶继续支持 [DeepSeek Harness SDK 适配器](deepseek-harness.md)。

## 维护内置组件描述

源码中的 `src/ergora/data/components.json` 提供内置角色与工具描述，目录版本为 `schema_version: 1`。角色保存能力要求、显示信息和新建项目的推荐绑定；组件保存已实现的驱动名称、能力、操作、平台、探测方式、配置字段及安装来源。`ergora tools list` 和 Web bootstrap 返回这些描述，绑定表单按其字段生成。ForgeKernel 与 mini 安装器也从此文件读取固定源码与提交。

复用已有 `command` 驱动时，可在随包目录中新增组件，使用 `implementation: "command"`、匹配的 `tool.const` 及现有配置字段，模板与页面无需增加厂商分支。重新构建并安装后生效。普通命令、`stage-json`、角色能力及可信验收规则仍由同一实现检查。真实驱动、资源清理与新操作语义需要代码适配与合同验收；仅增加描述不会自动支持新 SDK。

表单目前支持 string、number、integer、array 和 enum。`x-ergora-*` 字段仅提供表单枚举标签、平台默认值、项目 task queue 默认值与输入步长。描述不会注入已保存绑定或运行快照，也不改变 Agent 运行时默认值。核心使用同一配置 JSON Schema 进行结构校验，既有角色、路径、URL 和可信门禁继续由业务所有者负责；具体类型、错误路径及兼容规则见[结构化格式合同](../architecture/contracts/formats.md)。目录不加载用户 Python 插件，也不保存密钥值。

运行 `ergora project role-bindings PROJECT_ID`，可在 `model_catalog` 中查看各后端支持的调用模式，包括 pi 的 `text-only` 和 `task-mcp`。任务 MCP 仅读取所选叶及其祖先的固定资源、挂载的外部制品与冻结仓库视图；Claude 使用 bare 模式认证，Antigravity 通过 Linux Landlock 隔离进程。[通过任务 MCP 读取固定附件](../definitions/workflows/leaf-calls.md#通过任务-mcp-读取固定附件)

独立组合调用前可用 `workflow plumbing check-input` 检查[能力与权限链](../definitions/workflows/leaf-calls.md#调用前查看能力与权限)。报告结合当前后端合同与原准入规则生成。实际调用会重复准入检查并保存相同结构的 policy。新增受限后端必须为对应模式实现 `composition_policy`。

## 专长工作实例的可写调用

正式 `work-units` 将每个原 work unit 映射到冻结的 implementer 实例，配置与支持范围见[工作流合同](../definitions/workflows/contracts.md)。`workspace-task-mcp` 复用同一后端接口、固定资源服务、原生进程监督与调用记录；Codex 显式开启 workspace shell/file 工具，并关闭 ambient 规则、Skill、插件、hook、web 和隐式子 Agent。推理配置继续仅消费白名单字段。policy 分别记录原生工具配置与缺少 OS/网络隔离的事实，不将权限提示词当作强制隔离。

调用证据包含原 formal-call、完整输入快照与 prompt、实际 argv/cwd/stdin SHA、MCP 原生回执、结构化结果与最终原 work receipt。提交和确定性检查由可信 Executor 完成。该 workspace 模式目前仅支持显式选择 `current-container` 的 Linux/WSL2 Codex；Claude 保持已支持的只读审查模式，未验证的新可写组合会被拒绝。在旧的独立只读入口修改 mode 不能获取写权限。

## 实现与审查

绑定 `{"tool":"codex","model":"MODEL_ID"}` 或 `{"tool":"claude-code","model":"MODEL_ID"}`。省略 `model` 字段则使用工具自身配置；认证沿用工具的环境或登录状态。对于自定义工具，使用 `{"tool":"command","argv":["/path/to/tool","arg"]}`：prompt 通过 stdin 传入，工作目录为已登记项目根目录，不进行 shell 拼接；相对可执行路径相对项目根目录解析。

`ergora workflow plumbing agent run` 每次启动独立进程。Codex 使用临时会话，审查者**默认**使用只读 sandbox；已保存绑定可显式覆盖为其他受支持的 sandbox。在 Linux 上，`current-container` 使用当前受信任容器与用户权限。调用前可通过 `ergora project show --effective PROJECT` 查看审查者的有效绑定及其来源；调用记录也会保存该绑定与配置快照。Claude 审查者限制内置读取工具并使用严格空白的 MCP 配置。这些限制仍取决于工具实现与实际用户/容器环境，不能证明操作系统级隔离；新入口不会为求执行成功而自动移除 sandbox。

普通 `ergora workflow plumbing agent run` 在已登记项目目录中调用工具，不具备正式工作流外层的 checkout 与前后 HEAD 监控。正式六阶段额外检查只读阶段未修改候选工作区，并核验候选与独立审查证据。独立进程、后端只读设置、正式候选门禁与操作系统隔离需分别评估，互不替代证明。

退出码、超时和 SIGINT 取消均会保留；命令结束时会清理同进程组的派生子进程。工具必须作为受控前台命令运行。机器故障后遗留的 running 记录不是可靠的恢复终态，需要操作员对账；正式工作流恢复由参考 Temporal 实现承担。返回成功仅证明命令正常退出，不代表正式代码审查批准。

继续阅读：[配置与认证 Agent](configuration.md) · [调用与检查冻结的工作流叶](../definitions/workflows/leaf-calls.md)。
