# 工作流数据与执行合同

[English](../../../definitions/workflows/contracts.md) · 简体中文 · [文档目录](../../../README.zh-CN.md)

## 结构继承、控制依赖与具名数据

模板的“父/子”关系是版本化的数据关系，专长 Agent 则是独立的完整定义包，无需为每位专家编写 Python 子类。同一精确定义可多次实例化；完整实例路径用于区分权限、材料来源、并发计数、后端选择与会话。

|关系|含义|现行规则|
|---|---|---|
|结构父/子|工作流嵌套工作流或 Agent 实例|每个叶累积全部结构祖先声明的 Skill/instructions/context，再追加自身材料；不读取兄弟节点或控制前驱的私有材料|
|控制依赖|`depends_on` 决定可运行顺序；显式 all-join 等待所列分支|静态有界 DAG 拒绝环；正式阶段仅执行受支持的投影，不支持画布重调度|
|具名数据|输入绑定到父输入或已声明依赖的输出|端口既不建立继承也不授予权限；实际值在原生产者回执与声明产物核验通过后交付|

每个工作流的权限受其结构父级与操作员显式授权约束；每个 Agent 节点进一步受所属工作流约束。写入仅允许在声明的工作区范围内进行。若收窄读取范围导致继承材料不可读，编译会直接拒绝，而不会丢弃祖先材料继续执行。相同材料字节可去重，但所有逻辑 ID 与来源均保留；相同 ID 对应不同内容，或相同 Skill 加载名称对应不同目录树时均会被拒绝。

新增资源仍须沿整条父链具备访问权；提权须逐级发布必要父/子的新精确版本并更新引用（最后发布根），不得绕过父级。普通包附件不会仅因随包存储就进入作用范围。预算限制包含每个祖先实例的材料预算与并发配额；超限会显式拒绝，而不是截断后仍宣称完整继承。完整定义/准入与模型实际逐页读取属于不同证据，后者需要原始 `list/read` 回复。

## 定义与数据流

包入口为 `workflow.json`，格式见 [工作流 schema](../../../../src/ergora/data/schemas/workflow-definition.json)。仅接受 JSON，允许可选 UTF-8 BOM；重复 JSON 键和未知字段会被拒绝。包目录树与资源遵循[Agent 定义资源与存储边界](../resources.md#资源与存储边界)的摘要、路径、大小、目录限制及同平台恢复合同。

|字段|消费者与含义|
|---|---|
|`schema_version`、`id`、`version`、`description`|版本库与 CLI 展示；格式版本为严格整数 `1`，ID 使用小写 kebab 格式，版本由三段精确数字组成，无隐式 latest。|
|`resources`|有序本地 instructions/context/Skill，可为空；复用 Agent 资源格式与完整摘要检查。|
|`inputs`|输入端口名称数组；静态检查映射，正式 `dag` 按冻结绑定投影根任务或已完成前驱的具名输出。|
|`outputs`|输出端口 → 来源绑定，取自本工作流输入或本地节点输出。|
|`nodes`|Agent 引用、Workflow 引用、all-join，以及独立的 `verify-evidence`、`verify-fixed-check`、`tool` 与 `choose-agent` 操作，共同决定实例与本地图。|
|`permissions`|本工作流的请求/子级上限；沿完整结构祖先链并与项目授权共同检查。|
|`limits`|本子树的深度、实例、并发与完整静态材料上限；根与项目总限额覆盖全部子树。|

Agent/Workflow 引用必须包含 `kind`、`id`、`version` 与 `digest`。`digest` 标识整个包目录树，可由 `check`/`import`/`show` 获取，而非单个 JSON 文件的 SHA。每个节点拥有本图唯一 `id` 与显式 `depends_on`。Agent 节点还包含 `role`、`permissions` 和恰好一个 `task` 输入，结果端口固定为 `result`，且目标 Agent 必须支持该角色。Workflow 节点的输入/输出由精确目标版本声明。

`{"input":"task"}` 传递工作流输入的完整值；`{"node":"implement","output":"result"}` 传递直接依赖节点的一个完整具名输出。引用不会隐式添加依赖。端口值是运行期消费的不透明数据，静态检查在执行前解析引用。

在独立 Workflow 中，Agent 或子工作流输入可通过 `{"fields":{"request":{"input":"task"},"analysis":{"node":"analyze","output":"result"}}}` 组装为一个对象。每个字段使用一条普通绑定；字段名须唯一且符合端口命名语法，数量为 1 至 32。所有引用的前驱节点都必须列入 `depends_on`。独立图根据原输入与已完成输出组装对象，在预留后继 Agent 前应用完整输入与提示上限。具名字段绑定由独立图路由支持；单叶调用仍由调用方提供完整任务。

`{"id":"gather","join":"all","depends_on":["structure","correctness","test-value"]}` 声明汇合，其 `result` 输出为所有依赖分支完整具名输出的映射。汇合是等待所有列出分支的数据屏障。正式只读并行审查要求根输出指向覆盖所有叶的显式 all-join；原可信运行器在核对每个必需分支的候选、会话与回执后才产出聚合引用。静态 all-join 本身既非多数票，也不是人工批准。

## 原始固定验证证据

在 Workflow 定义（`schema_version: 1`）中使用 `operation: "verify-evidence"` 并通过独立图路由执行。编译器将该实例记录为 `verify-evidence` 类型，其 `source` 绑定必须沿工作流输入端口追溯到显式提供的根输入（嵌套工作流与根均适用）。以下片段将该操作的固定 `result` 端口暴露为工作流输出：

```json
{
  "schema_version": 1,
  "inputs": ["source"],
  "outputs": {"evidence": {"node": "verify", "output": "result"}},
  "nodes": [
    {
      "id": "verify",
      "depends_on": [],
      "operation": "verify-evidence",
      "inputs": {"source": {"input": "source"}}
    }
  ]
}
```

定位器绑定原 `task_id`、`run_id`、`event_id`、`candidate_sha` 与 `receipt_sha256`。原生读取器对照原历史、完整检查结果与进程记录重新校验该精确成功的固定验证作业；证据缺失或不匹配会使节点失败。读取成功返回定位器、原项目与项目修订、`check_results_sha256`、`fixed_check_ids` 与 `status: validated`。检查执行、批准、发布及对原任务的修改仍由各自既有正式所有者承担；独立图输入与运行要求见[读取原始固定验证证据](compose.md#读取原始固定验证证据)。

## 条件 Agent 路由

Workflow 的 `choose-agent` 节点从其唯一依赖（同级分析器 Agent）的 `result` 获取 `source`，并在 `branches` 中按顺序列出 1 至 8 个不同的同级 Agent ID。每条分支直接依赖选择器并可使用无条件输入。每个分析器对应一个选择器，每条分支仅归属一个选择器。原分析器回复必须包含 `artifacts.route`，其值为所列本地 ID 或表示明确不跟进的保留值 `none`。现有 Agent 运行器校验并保存原结果；路由缺失或无效会在派发任何分支前使整图失败。

选择器的 `result` 返回所选本地 ID 或 `none`。all-join 等待所选路径并记录跳过的分支。

`run.json` 中 `route_decisions` 的每条记录将选择器决定绑定到分析器的精确来源实例、原 run ID、输入摘要与结果摘要，并按声明顺序记录可选与跳过的完整实例路径及所选路径（或 null）。通过保存的分析器 run ID 与 `ergora workflow plumbing graph leaf` 可读取原输入与回复。

## 静态必需与建议审查声明

在统一 `schema_version: 1` 的 `WorkflowDefinition` 中，每个 `role: reviewer` 的 Agent 节点可按需声明 `review_requirement: required` 或 `advisory`。这是工作流实例职责，同一专家在不同节点可承担不同职责；AgentDefinition 同样采用严格整数 `schema_version: 1`。其他角色、子工作流引用与 join 不接受该字段。更改嵌套审查叶的职责须保存新子定义版本并沿父链更新精确引用；权限、Skill 与上下文继承规则不变。

例如，[review-requirements](../../../../examples/composition/review-requirements/workflow.json) 将结构审查设为必需、测试价值审查设为建议：

```bash
ergora workflow plumbing check examples/composition/review-requirements
ergora workflow import examples/composition/review-requirements
ergora workflow preview review-requirements 1.0.0 --grant examples/composition/preview-grant.json
ergora workflow plumbing prepare-manifest review-requirements 1.0.0 --grant examples/composition/preview-grant.json --directory ./review-requirements-manifest
```

先按[工作流组合示例](compose.md#运行示例)导入结构审查者与测试价值审查者。预览在统一 `composition-preview`（`schema_version: 1`）中展示各叶声明，完整包与备份保留原身份。

正式开发支持该组合；配置见[工作流组合](compose.md)。组合至少包含一名必需审查者，且所有必需与建议分支均须完成。所选输出必须指向覆盖所有成员的显式 all-join（单个审查者亦然）。仅在核验同一候选、独立会话、完整产物与实际模型意见后，可信运行器才允许建议性 `request-changes` 连同原发现进入汇合；其原回执保持 `FAILED`，汇合记录职责与意见。必需的修改请求、运行失败、缺失输出、超时、合同违反及未确认清理仍阻塞推进。独立 `run-input` 只调用选定叶，不聚合工作流，也不产生正式批准。

历史开发任务契约及其绑定候选的证据参见[原执行器文档](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/zh-CN/definitions/workflows/contracts.md)。
