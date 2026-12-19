# Agent 外围环境与 Skill 精简：参考设计

[English](../../operations/agent-environment-reference.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

这份参考设计用一个示例说明工程团队如何组织编码 Agent 的外围环境。环境由你管理，请根据客户端的发现机制、信任边界与安全策略调整。Ergora 不要求采用这些约定。

## 1. 设计外围环境

```text
通用工程判断
      ↓
工作区契约
      ↓
会话能力探测
      ↓
按任务选用的可移植 Skill
      ↓
编码 Agent 客户端
      ↓
按需调用 Ergora
```

指令描述期望行为，探测结果记录本次会话的事实，Skill 说明如何使用某项能力。实际操作权限取决于宿主策略和显式授权。例如，发现测试工具并不能证明可以运行项目代码。

标准 OpenAI 兼容客户端、Gemini、Claude 和 Pi 的指令优先级、钩子格式与发现目录可能各异，请以所用版本为准。Ergora 的受限调用可以屏蔽环境中的配置、钩子与 Skill。外围客户端发现资源不会将其导入 Ergora。

## 2. 四条核心原则

1. **独立判断，放下沉没成本。** 新证据出现时重新判断，保留明确需求，解释影响结果的分歧。
2. **用 75/25 提醒自己优先考虑减法。** 先评估保持现状、移除冗余步骤、复用工具或局部修复的效果。有证据支持时再增加能力，保留已验证的检查和快速路径。这个比例是实用经验，没有实测最优值，也不设删减配额。
3. **在能触发故障的条件下验证。** 选择足以暴露硬件、存储、并发与默认设置风险的最小真实负载。仅在本地测试无法判定共享存储上的竞态。
4. **按需发现工具。** 先查看能力名称，任务需要时再读取相关指令与专业资料。

授权、独立验收和持久证据不会因模型变强而失去必要性。合适的指令长度、推理力度和 Skill 的作用取决于模型与客户端。升级后，用相同的留出任务和预算对比新旧方案，检查正确性、遗漏的约束、耗时和成本。

## 3. 精简分层指令

在 `<client-config>/<global-instructions>` 中保留可复用的判断原则。

```markdown
# 工程判断

- 区分观察、假设和待解问题。
- 出现更强证据时调整方案。
- 新增实现或工具前先检查现有选择。
- 验证结果并说明覆盖缺口。
```

在 `<workspace>/AGENTS.md` 或客户端支持的同类文件里记录项目约束。

```markdown
# 工作区契约

- 遵守本仓库的职责边界与兼容性规则。
- 保留授权、恢复与性能保证。
- 交付前覆盖真实故障条件。
- 每项操作决策只保留一处现行依据。
```

核对客户端继承哪些文件以及加载顺序。在最合适的范围内只写一次规则。按客户端规定的优先级和项目职责处理冲突。若权限不清，先澄清有争议的操作。

## 4. 推理档位与会话选择

以下 TOML 形式的伪配置展示可分别选择的参数。使用时按客户端文档转换字段。审批、沙箱和获准的网络路由由宿主管理。凭证只引用环境变量名。

```toml
[profiles.routine]
model = "<model-fast>"
reasoning = "standard"

[profiles.deep]
model = "<model-deep>"
reasoning = "high"

[session]
continuity = "task-dependent"

[provider]
credential_env = "MODEL_API_KEY"
```

| 任务 | 选择示例 | 验证方法 |
|---|---|---|
| 行为明确的局部改动 | `routine` | 复现缺陷并运行针对性测试 |
| 原因不明的跨模块故障 | `deep` | 核对一手资料并独立复核 |
| 迭代优化 | `continuous-session` | 保留原始测量，在里程碑重新独立审查 |

会话延续策略可以搭配任一推理档位。分别记录请求力度、供应商实际确认的行为、结果质量和成本。无法观测的行为标为未知。

## 5. 一次性启动探测

受信任的宿主可在 `SessionStart` 时执行一次探测，随后让进程退出。零守护进程设计不留下周期性后台工作。启动本身仍有开销，需要在目标机器上实测。

```python
import json
import shutil

tools = ("git", "rg", "jq", "pytest")
print(json.dumps({
    "available_tools": [name for name in tools if shutil.which(name)],
    "workspace_storage": "unknown",
}))
```

下面是事件绑定示意。使用可信解释器和搜索路径，在检出目录之外运行独立管理的钩子。探测只检查名称，不执行发现的工具、不安装软件包、不连接服务，也不修改仓库。

```yaml
event: SessionStart
command: ["python3", "-I", "<trusted-config>/hooks/session-probe.py"]
timeout_seconds: 2
```

客户端适配器负责执行超时限制并校验 JSON 对象。只接受白名单内的工具名称和已知存储类别。本例始终将存储标为 `unknown`。丢弃意外字段和格式错误的报告。不要转发原始诊断、绝对路径、环境变量值或秘密。

分别测试正常报告和缺少一个可执行文件的搜索路径。缺失的名称应从报告中消失。平台不受支持、超时或载荷无效时，将探测标为不可用，使用工具前另行核验前提条件。

## 6. 跨客户端 Skill 单一真源

每个可复用 Skill 只保留一个可编辑目录。优先使用原生发现。若客户端能安全跟随链接，可按需链接选定目录，保留原有客户端目录。项目专属材料留在项目内。以下示例不会安装任何资源。

```text
~/.agents/skills/
├── source-outline/
│   ├── SKILL.md
│   └── references/language-support.md
├── structural-search/
│   ├── SKILL.md
│   └── references/patterns.md
└── change-review/
    ├── SKILL.md
    └── references/evidence.md

<client-A>/skills/source-outline/ → ~/.agents/skills/source-outline/
<client-B>/skills/structural-search/ → ~/.agents/skills/structural-search/
<workspace>/.agents/skills/
```

### 源码提纲

```markdown
---
name: source-outline
description: 深入阅读前梳理陌生文件的结构。
---

用可用的语法分析工具定位声明和导入。
阅读对应源码范围，报告尚未确认的关系。
遇到不支持的语言时查阅 references/language-support.md。
```

### 结构化搜索

```markdown
---
name: structural-search
description: 定位语法模式和相关调用方。
---

选定源码语言和典型调用，例如 sample(value)。
查看已安装工具的帮助，编辑前先核对命中位置的上下文。
组合模式见 references/patterns.md。
```

### 变更审查

```markdown
---
name: change-review
description: 按需求审查已固定的变更。
---

确认基线、候选与预期行为。
根据风险检查调用方、故障路径和测试。
证据示例见 references/evidence.md。
报告可复现的问题及不确定性，允许零发现。
```

## 7. 六步上下文与 Skill 精简清单

| 步骤 | 操作 | 可观察结果 |
|---|---|---|
| 1. 盘点与精简 | 清理失效或重复的 Skill，解决冲突，将项目专属内容移入工作区。 | 每个可发现的 Skill 都有用途和负责人。 |
| 2. 按需展开 | 将触发条件、边界和常用操作保留在 `SKILL.md`，专业细节移入 `references/`。 | 常规任务只加载相关指令。 |
| 3. 清理历史规则 | 用修复或回归测试替代重复禁令和强制发现数量。 | 每条保留的限制都保护当前仍有效的约束。 |
| 4. 缩小 MCP 暴露面 | 与结构化 CLI 比较发现开销、能力与权限，保留必要的有状态或权限受限工具。 | 移除未使用的工具，同时保留隔离和所需功能。 |
| 5. 归档过时材料 | 原位更新现行指令，将旧计划、草稿和临时输出移出发现与发布目录。 | 搜索结果指向现行规范。 |
| 6. 核对客户端设置 | 清理过期的信任项、插件、钩子、模型引用和环境假设。 | 新会话显示预期的能力和权限。 |

Ergora 的实际行为见[安装与认证](../agents/configuration.md)、[后端模式](../agents/backends.md)、[Agent 定义](../definitions/agents.md)、[资源修订](../definitions/resources.md)、[授权与预算](../definitions/workflows/permissions.md)及[预设目录](../definitions/workflows/compose.md)。[Autopilot](autopilot.md)说明选择与冻结，[Skill 评测](../improvement/skills-and-evaluation.md)说明导入、采用与回退，[正式审查](../review/invoke-and-aggregate.md)说明独立核验。

最后用新会话执行一项代表性任务。比对发现结果与实际可用工具，检查上下文是否混入无关材料或凭证，再模拟缺少工具的情况。确认客户端明确报告缺口，并且验收所需的证据没有减少。
