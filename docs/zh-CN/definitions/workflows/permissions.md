# 继承资源、权限与静态预算

[English](../../../definitions/workflows/permissions.md) · 简体中文 · [文档目录](../../../README.zh-CN.md)

## 完整继承与冲突

每个叶按 root → parent → 自身的顺序拼装所有祖先的 Skill 指令与上下文，以及各层的初始指令。组合模板本身不额外引入模型调用。预览提供每份完整正文、内容身份、全部来源、完整拼装正文和 SHA；Skill 的必读正文是 `SKILL.md`，目录中的脚本和其他附件保留为按需读取资源。

相同逻辑资源 ID 对应不同内容或类型会被拒绝。同名 Skill 按其实际 frontmatter 加载名称检查，不同目录树会被拒绝；名称与目录树一致时可合并，但保留全部逻辑 ID 与来源，并核验每个来源均可读。不存在覆盖祖先的“最后写入胜出”。兄弟节点与前驱的 Skill 不会被继承，前驱仅提供端口数据；重复引用不共享可变会话。

静态材料完整交付预览不证明模型理解、遵从或已实际读取。实际调用会固定原实例与当前任务正文，校验完整输入容量并保留装载证据；容量不足时直接拒绝，不静默截断。正式 `dag` 按其冻结版本加入显式绑定的前驱产物（[材料合同](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/zh-CN/definitions/workflows/contracts.md#专长写者与原工作单元)提供声明产物与可信检查/意见）；独立 `run-input` 仍只调用单个叶。

## 权限路径与预算

预览授权文件使用 schema 中的 `$defs/grant`：`schema_version: 1` 及完整 `permissions` 与 `limits`。[preview-grant.json](../../../../examples/composition/preview-grant.json) 为示例文件，操作员应按自身项目收窄；它目前是显式静态输入，不与项目配置或正式批准挂钩。

|权限字段|精确语义|
|---|---|
|`read`|可读逻辑子树数组，如 `workspace/src`、`definitions/agent/architecture-reviewer/1.0.0`；`definitions` 代表整个定义资产库。|
|`write`|可写工作区子树数组，如 `workspace/src`；不能声明对定义库的写权，写权也不隐式授予读权。|
|`shell`|是否请求运行子进程；Skill 脚本的存在本身不授予该权限。|
|`network`|允许搜索的非审查节点通过 `["web_search"]` 单独申请任务 MCP 搜索。按来源授权时使用精确规范 HTTP(S) origin 数组，如 `https://api.example.com`；主机须为小写 ASCII DNS 名（国际域名使用 punycode）或 IP 字面量，IPv6 须使用压缩形式，省略默认端口；拒绝路径、凭据、查询串、fragment、空白和通配符。|

路径使用 `/` 并按大小写敏感的路径段包含关系判断，`workspace/src` 不能授予 `workspace/src-other`；拒绝 `..`、宿主机绝对路径与 glob。逻辑 `workspace` 预留给执行期项目工作区，`definitions/{agent,workflow}/ID/VERSION/path` 表示精确包资源。这些路径不是当前操作系统挂载点，预览既不创建也不会自动强制执行它们。

根请求必须在授权范围内；子工作流请求不得超出其父级；Agent 节点不得超出所属工作流。逐层检查保证了传递地满足所有祖先。每个必读资源的全部来源路径都必须落在当前实例的读范围内，Skill 要求整个目录可读；收窄导致祖先材料不可读时会失败，而不会丢弃材料或静默提权。预览中的 `backend_request.sandbox` 仅为后端请求，不能覆盖该权限链，也不证明操作系统隔离。实际 `enforced`/`advisory`/`unsupported` 装载矩阵见[调用前查看能力与权限](leaf-calls.md#调用前查看能力与权限)。

四个 `limits` 字段全部必填；布尔值、浮点数和越界值均会被拒绝：

|字段|计数与支持上限|
|---|---|
|`depth`|根深度为 1，每个结构节点加 1；每个子树从 1 起计算局部深度，同时校验全部祖先与项目深度。最大 16。|
|`instances`|包含根、每次 Workflow 引用、每个 Agent 和 all-join，重复引用分别计数；受子树与全局双重约束。最大 512。|
|`concurrency`|各结构作用域的共享并发配额，叶预览列出所有作用域。正式并行审查同时遵守项目与所有祖先作用域上限；等待窄子树的分支不占用祖先容量。最大 64；独立叶调用不调度整图。|
|`material_bytes`|所有叶完整静态 prompt 的 UTF-8 字节总量（含来源标记），重复调用分别计入；受子树与全局双重约束。最大 1,000,000；不含未来端口值。|

这些是有限静态格式的硬上限，既不承诺性能、模型容量，也不承诺任意并发均可运行。更小的项目或子树限额可在编译阶段拒绝超限组合。

独立分支可分别选择不同后端、模型和[思考强度](../../agents/backends.md#为每个-agent-设置思考强度)。例如在正式任务的 `composition.backend_overrides` 中分别配置：

```json
{
  "root/structure/review": {
    "binding": {"tool":"codex","reasoning_effort":"high"},
    "reason": "结构设计审查采用较高推理强度"
  },
  "root/correctness/review": {
    "binding": {"tool":"claude-code","effort":"medium"},
    "reason": "正确性审查使用独立后端"
  }
}
```

路径必须指向当前 manifest 中的实际叶，每个后端均须通过所选模式的能力检查；任务页面的组合配置可生成同等绑定。正式审查与工作单元运行器在依赖就绪且共享配额允许时启动分支。执行与审查后端的多样性仍遵循原 `diversity` 配置。`ergora workflow plumbing run-input` 仅调用单个叶；任意混合节点图与一般 Repeat 执行仍由实施计划另行覆盖。

这些显式逐 Agent 等级保存在精确定义与冻结任务绑定中。请求值、向原生 CLI 参数/配置的投影值，以及实际观察到的原生值是三项独立事实；缺少原生证据时，实际应用保持未知。统一的 fixed/preset/planner/automatic 调优选择仍是后续工作；现有工作流 preset 不实现调优 preset。不存在隐式的等级/模型回退或预算扩容。各模式具体限制见[选择与调用 Agent 后端](../../agents/backends.md#为每个-agent-设置思考强度)。

继续阅读：[修订与分享精确工作流版本](revisions.md) · [调用与检查冻结的工作流叶](leaf-calls.md)。
