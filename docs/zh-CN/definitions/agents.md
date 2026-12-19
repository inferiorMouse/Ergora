# 创建与修订专长 Agent 定义

[English](../../definitions/agents.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

Agent 定义包保存一名专家的角色、专长、后端、初始指令、上下文和 Skill 资源。同一个后端可拥有多份互补定义；同一份定义之后也可服务多个模板。当前入口提供静态检查、导入、查看和分享功能；导入定义包不会运行其中的命令或脚本。

项目角色使用已保存的绑定。组合按 ID、版本及摘要解析每个 Agent。[角色绑定](../agents/backends.md) · [组合工作流](workflows/compose.md)

## 当前可用性与运行边界

定义导入、静态图预览与已保存 manifest 均不证明后端已安装、已认证、模型具备能力或获准执行。Skill 与上下文沿完整结构祖先链累积，同时每个子节点的权限必须保持在父节点与项目授权范围内。新定义或绑定不会改写任务已冻结的后端、资源或合同；恢复已有任务须沿用其原始身份。

内置预设专家采用默认异构路由策略：负责思考方向、调研分析、方案设计与监管审查的叶节点（`ergora-blind-optimization-proposer`、`ergora-measurement-reviewer`、`ergora-dev-reviewer`、`ergora-architecture-reviewer`、`ergora-code-quality-reviewer`、领域专家与报告作者）默认选择 `antigravity-cli` `gemini-4-neon-xhigh`（`effort: "xhigh"`，默认要求 Linux 或 WSL2，除非显式授权切换后端）；负责代码修改与实验执行的叶节点（`ergora-optimization-executor`、`ergora-dev-implementer`）默认选择 `codex` `gpt-6.3-astra`（`reasoning_effort: "high"`，Linux `workspace-task-mcp` 默认配置 `sandbox: "current-container"`）；正交审查中的另外两轴（`ergora-correctness-quality-reviewer`、`ergora-test-quality-reviewer`）默认选择 `codex` `gpt-6.3-astra`（`reasoning_effort: "xhigh"`）。自定义或可复用开发 Agent 可在可选的 `invocation_minimum` 中声明所需后端工具（省略 `tool` 时默认为 `codex`）、模型与对应推理强度下限（`codex` 用 `reasoning_effort`，`claude-code`、`antigravity-cli` 与 `pi` 用 `effort`）——例如规划、契约设计与 kernel 候选设计使用 `max`（声明 planner 角色的可复用开发 Agent 在 inspector 和 implementer 角色上也沿用相同的 Agent 级 `max` 下限），不含 planner 角色的长程实现定义至少使用 `xhigh`，审查与纯文档定义至少使用 `high`。同后端同模型上调允许，低于下限、缺少强度或模型，或切换后端/模型会在调用及正式任务校验时失败（除非通过 `--allow-provider-switch` 或正式任务 `backend_overrides` 的 `allow_provider_switch: true` 并附明确原因授权切换，且仍须满足映射后的推理强度下限）。明确限定范围的短程实现定义可声明 `medium`；当前没有独立的短程内置模板。通用自定义定义可省略下限。请求值与实际原生行为仍作为独立证据核验；planner/automatic 选型尚未实现。

内置的 `ergora-evidence-report-author` 与 `ergora-review-triage-reviewer` 最低要求均为 `xhigh`。仅覆盖思考强度时，会在同一 Antigravity 模型系列中选择匹配的固定档位。显式指定的模型与思考强度必须一致。

受限组合调用会忽略环境中的用户配置。若使用自定义 provider，通过 `--codex-config ./inference.toml` 提供原始推理配置并保留环境变量凭据引用；模板不保存 provider 或私有路径。显式模型/强度会覆盖该配置中的对应项，同时保留 provider 配置。省略 `--backend` 时继承模板 binding；选择同一后端时保留模板中未指定的字段。

工作流清单为每个所选叶节点保留祖先指令、Skill 和收窄后的权限。

## 内置专家

`ergora workflow install-preset engineering-review` 导入四名独立审查者及其工作流。参阅[随包目录](workflows/compose.md#使用内置领域组合)。每个实例固定 Agent 的准确版本，按需选择后端。修订资源后沿父引用发布新版本。

Web 控制台的“Agent 与组合库”可在未注册项目时导入这些组合，选择精确 Agent 版本并查看标准正文、自身完整资源与包文件身份；操作见[在页面浏览与预览定义](workflows/compose.md#在页面浏览与预览定义)。默认后端仅是请求；导入成功不证明认证通过。下载定义 JSON 只保存 `agent.json` 正文；包含 Skill 附件的完整可移植包仍使用下文的 `export`。当子工作流引用该 Agent 时，选择并预览对应工作流可查看该实例的全部祖先资源和装配后的指令。

## 使用已有示例

安装 Ergora 后，可在仓库根目录直接运行以下命令（无需注册项目或启动服务）：

```bash
ergora workflow agents check examples/agents/kernel-implementer
ergora workflow agents import examples/agents/kernel-implementer
ergora workflow agents import examples/agents/architecture-reviewer
ergora workflow agents list --role reviewer
ergora workflow agents list --specialty cuda
ergora workflow agents show architecture-reviewer 1.0.0 --material
ergora workflow agents export architecture-reviewer 1.0.0 ./shared-architecture-reviewer
```

`check` 不创建或迁移 State；加 `--material` 可查看完整必读材料。`import` 将定义包复制到持久 State，之后可移除源目录。`show` 每次读取都会重验内容。`export` 仅写入新目录；导出结果可在保持原文件字节与可执行位语义的另一环境中导入。示例位于仓库的 [examples/agents](../../../examples/agents) 目录，而非单独安装的系统 Skill；仅安装 wheel 的用户可从该目录获取示例包。

[kernel 实现者](../../../examples/agents/kernel-implementer/agent.json)专注 CUDA/Triton 与测量，[架构审查者](../../../examples/agents/architecture-reviewer/agent.json)专注职责与依赖。两者当前都默认使用 Codex，以展示同一后端上的不同专家。正式审查准入默认优先选择与实现者不同的后端；同后端回退须记录原因，也可要求严格异构。示例提示与 Skill 仅作为起点，未经模型效果评价。

## 创建与修改定义

定义包必须包含 `agent.json`，遵循 [schema v1](../../../src/ergora/data/schemas/agent-definition.json)；当前只接受 JSON，编码为 UTF-8（接受 BOM）。定义字段如下：

|字段|用途与约束|
|---|---|
|`schema_version`|严格整数 `1`；未知版本拒绝。|
|`id` / `version`|小写 kebab ID 与 `MAJOR.MINOR.PATCH` 版本；读取必须指定精确版本，无隐式 latest。|
|`description`|描述专家用途。|
|`roles`|专家可承担的现有角色；逐项复用后端能力校验。|
|`specialties`|用于 `list --specialty` 的专长标签；既不授予权限也不证明模型能力。|
|`backend`|现有工具绑定，复用组件配置；不探测可用性，也不安装或认证后端。|
|`invocation_minimum`|可选后端、模型与思考强度下限，例如 `{"model":"gpt-6.2-sol","reasoning_effort":"high"}`（默认 `codex`）或 `{"tool":"antigravity-cli","model":"gemini-4-neon-xhigh","effort":"xhigh"}`；默认后端与实际覆盖均须满足。|
|`resources`|有序资源列表，逻辑 ID 唯一，且必须有且仅有一份 `instructions` 资源。|

每个 `resources` 条目包含 `id`、`kind` 和 `path`。`instructions` 与 `context` 指向非空文本文件并要求 `sha256`。`skill` 指向包含合法 `SKILL.md` 的完整目录并要求 `digest`，其目录名必须与 frontmatter 的 `name` 一致；摘要覆盖 Skill 中的所有文件。查看材料返回完整 `SKILL.md` 指令，脚本和其他按需资源保持文件形式。

AgentDefinition v1 不保存权限字段。同一专家在不同组合实例中的权限由所属 Workflow 节点及所有结构祖先共同约束，增加专家材料不会改变这些权限。要将新专家资源引入既有组合，须[沿完整依赖链发布资源修订](workflows/revisions.md#沿完整依赖链发布资源修订)，再固定新根与输入；实际附件读取见[工作流叶调用](workflows/leaf-calls.md#核验附件完整读取)。

多个不同路径的实例可引用同一 Agent 定义。路径区分调用身份，完整引用固定共享的专长、指令和默认后端。各实例可在受支持的调用入口显式覆盖后端。审查职责属于引用该 Agent 的 Workflow Agent 节点；若嵌套模板需要不同职责，须先发布对应子模板修订，父 Workflow 引用不能携带覆盖字段。详见[工作流修订指南](workflows/revisions.md#重复实例职责与后端选择)。

编辑示例后刷新资源摘要再运行 `check`。以下 Python 示例用于本地刷新摘要，将 `my-agent` 替换为你的目录：

```python
import hashlib
import json
from pathlib import Path
from ergora.storage.assets import digest_tree

root = Path("my-agent")
definition = json.loads((root / "agent.json").read_text(encoding="utf-8-sig"))
for resource in definition["resources"]:
    path = root / resource["path"]
    if resource["kind"] == "skill":
        resource["digest"] = digest_tree(path)[0]
    else:
        resource["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
(root / "agent.json").write_text(json.dumps(definition, indent=2) + "\n", encoding="utf-8")
```

同一 `id/version` 只能标识唯一一份内容。导入相同包幂等，修改已登记版本会被拒绝，须递增版本号后再导入。后端绑定字段（如模型）、JSON 排版、换行和脚本可执行位的变化都会改变包摘要。摘要覆盖每个普通文件（含未声明附件）；空目录和修改时间不参与身份计算。

POSIX 与 Windows 的可执行位语义不同。跨系统复制含可执行资源的 Skill 可能导致摘要不匹配并显式拒绝；可移植路径不保证保留可执行位。需要跨平台移植时，应显式创建并核验适合目标系统的新版本与摘要；不会静默丢弃可执行位或改写已登记身份。State 备份仍仅支持在原平台恢复。

## 从固定原包派生新版本

仅修改标准正文时，可保留原包全部文件并直接提交完整的 `agent.json`。先用 `show` 取得原版本的 `digest` 和 `definition`，将 `definition` 另存为 `new-agent.json` 并更新版本及角色、专长或后端字段。将下方 `BASE_DIGEST` 替换为原包摘要：

```bash
ergora workflow agents revise architecture-reviewer 1.0.0 --base-digest BASE_DIGEST --document ./new-agent.json --check
ergora workflow agents revise architecture-reviewer 1.0.0 --base-digest BASE_DIGEST --document ./new-agent.json
```

`--check` 仅检查候选而不登记版本；省略该参数才发布。响应包含候选 `digest`、标准正文、文件/资源身份、固定 `base` 与 `published`，不产生临时目录。不带资源参数时仅重写 `agent.json`（UTF-8、排序键、两空格缩进、末尾换行），原包的指令、上下文、Skill 附件、未声明文件和空目录均完整复制。资源声明仍须与实际文件一致。修改文件内容请使用[修订完整资源文件](resources.md#修订完整资源文件)或导出/编辑/检查/导入。标准正文可用 JSON 提交，或使用 `--format yaml` 读取 YAML；库内仍存储标准 JSON。

原摘要不匹配会被拒绝；新正文仍经过当前角色/后端合同校验。相同 ID/version 不能发布不同内容，相同请求可重试；原版本始终保留。`check` 不预留版本号，并发发布仍可能导致版本冲突。派生既不运行或认证后端，也不修改引用原版本的工作流与任务。更新引用见[工作流修订](workflows/revisions.md#修订分享与恢复)。

本地 HTTP 入口与 CLI 共用同一所有者：`POST /api/agent-definitions/{id}/{version}/revisions/check` 仅检查，`POST /api/agent-definitions/{id}/{version}/revisions` 发布。JSON 请求体为 `{"base_digest": "原包的64位小写摘要", "definition": {完整的新正文}}`。两者均保留完整原包，不创建任务、批准或执行会话。

## 在控制台编辑专长 Agent

运行 `ergora ui web`，打开“Agent 与组合库”，导入内置组合或选择已有 Agent 的精确版本。在“字段编辑”中递增版本，编辑描述、角色、专长和后端请求，再点击“应用字段文本”。基础后端选择器仅填写配置；模型与选项仍须符合所选工具合同，选择成功不证明已安装或已认证。

也可以从[已发布嵌套关系图](workflows/revisions.md#查看已发布的嵌套关系图)中选择完整 Agent 实例路径，点击“打开所选精确定义”。此入口固定原 ID/版本/摘要；多个实例引用同一 Agent 时打开同一不可变定义。实例权限与输入绑定属于结构父工作流，需通过“打开结构父定义”修改。关系图按精确 Agent 索引匹配专长，不以最新版本替代。

关系图可按职责、专长、后端或完整路径搜索（例如 `reviewer codex`），保留未匹配结构；结果按钮可展开结构祖先并定位实例。完整实例表也可直接选择折叠结构内部的叶并查看全部继承材料。缺失的专长索引会显式提示，不能将未知当作具备。折叠与搜索仅影响页面展示，不改变 Agent 授权或所选后端。

工作流页面还可[比较两个已发布组合](workflows/revisions.md#比较两个已发布组合)，逐实例检查精确 Agent 引用、后端、角色、权限和完整继承材料。资源内容与来源版本分别展示，仅更改版本号不代表 Skill 正文改变。比较不会修改独立 Agent 定义或编辑缓冲；描述、专长等未出现在预览中的字段仍需打开精确定义查看。

也可以直接编辑“定义 JSON 原文”或“定义 YAML 原文”。先显式应用原文再点击“检查定义候选”，仅检查通过后才启用“发布新定义版本”。未应用的字段、JSON 与 YAML 分别保留，须先逐一应用或放弃，另一表示不能覆盖未处理原文。纯排版调整不会重新生成另一种格式；若语义变更需要替换其他自定义原文，控制台会先提示下载并要求明确确认同步。字段中的复杂 JSON 同样拒绝重复键。

发布成功后请保留精确发布回执。“以已发布版本继续编辑”会切换新基准并保留当前会话。若响应丢失，切勿修改基准或正文并当作原请求提交，应使用相同的基准与正文显式重试对账。检查不预留版本，发布仍可能遇到版本冲突且绝不覆盖已有版本。

浏览器缓冲按控制目录、类型、原 ID/版本/摘要及标签页隔离；刷新后重新选择原版本即可恢复缓冲，缓冲本身不是持久定义。恢复时使用共享转换器校验已应用 JSON/YAML 语义，同时保留无效的未应用文本。损坏的缓冲支持原样下载、重试校验或显式清除；存储配额耗尽时会提示并提供下载当前编辑缓冲。关闭标签页或换机前请发布或另行下载保存。浏览器历史最多保留 50 条记录，并在接近 4 MiB 预算（含完整资源操作字节）时逐出旧快照；即使最新一条单独超出预算也会保留，刷新后历史重新开始。

YAML 采用 JSON 数据模型：对象键必须为字符串，拒绝重复键、别名、循环和自定义标签；日期等有歧义字符串请加引号。转换最多支持 64 层深度和 100,000 个值（含映射键），HTTP 总请求上限为 4 MB。JSON/YAML 仅作为编辑表示，不会执行其内容；发布存储的仍是完整资源包中的标准 JSON。控制台文件操作见[在页面编辑资源与附件](resources.md#在页面编辑资源与附件)；较大修改可使用[CLI 资源修订](resources.md#修订完整资源文件)或导出/编辑/检查/导入。下载单个正文不包含附件，分享定义请导出完整包。

## 历史资产与当前准入

对于已存储定义包，`show`/`list`/`export` 校验版本化结构与完整内容；备份与恢复还校验工作流递归引用。两者均独立于当前可选角色/后端。即使升级移除某工具或收紧配置规则，完整旧材料仍可读取与导出；缺文件、篡改和身份漂移仍会失败，且不会自动重写历史内容。

即使角色已退出当前运行目录，`list --role` 仍可按历史角色标签过滤。`check`/`import` 则同时执行当前角色与后端合同检查（包括重复导入同一定义包时的重新准入）。工作流 `preview` 对引用的 Agent 也采用当前准入。因此历史读取成功不证明后端当前可用或获准执行，导出的旧包也可能无法在当前规则下重新导入。要改用替代工具，须显式发布新 Agent 版本及引用它的新工作流版本，绝不修改既有版本。

完成静态工作流预览后，可在控制台显式将当前根及所有 Agent/Skill 附件保存为完整 manifest，或通过 `ergora workflow plumbing freeze-manifest` 绑定原预览摘要。不同后端的正式准入与写入者信任仍在任务交接时检查；详见[工作流组合与冻结](workflows/compose.md#固定当前预览到持久控制目录)。

正式任务页面可为[每个组合实例选择后端](workflows/compose.md)，不会改变该 Agent 的默认请求或其他引用实例。审查者默认遵循精确定义；可写实现者必须显式提供后端/执行边界覆盖及原因。后端表单与项目绑定共享组件 schema。选择本身不证明认证或该执行模式受支持；正式任务预览会重新核对原合同。
调用已准备的输入前，先核对叶路径和生效绑定。[单叶调用](workflows/leaf-calls.md)
继续阅读：[修订与读取完整定义资源](resources.md) · [组合与冻结工作流](workflows/compose.md)。
