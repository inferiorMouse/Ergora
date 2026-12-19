# 修订与分享精确工作流版本

[English](../../../definitions/workflows/revisions.md) · 简体中文 · [文档目录](../../../README.zh-CN.md)

## 修订、分享与恢复

仅修改工作流标准正文时，先用 `show` 取得精确原版本的 `digest` 和 `definition`，将 `definition` 另存为 `new-workflow.json`，再调整版本、节点或依赖引用。将下方 `BASE_DIGEST` 替换为原包摘要：

```bash
ergora workflow plumbing revise kernel-delivery 1.0.0 --base-digest BASE_DIGEST --document ./new-workflow.json --check
ergora workflow plumbing revise kernel-delivery 1.0.0 --base-digest BASE_DIGEST --document ./new-workflow.json
```

`--check` 不发布版本；省略它才沿现有库发布。两者均复制完整原包；未提供资源参数时仅用 UTF-8、排序键、两空格缩进与末尾换行重写 `workflow.json`，返回候选身份、固定 `base` 与 `published`。指令、上下文、完整 Skill 树、未声明文件和空目录均保留。修改资源请使用下文资源修订或 export/edit/check/import。此入口接受完整 JSON 正文，也支持通过 `--format yaml` 读取 YAML；页面操作见下文。

与单包 `ergora workflow plumbing check` 不同，`revise --check` 使用当前库解析完整递归依赖并检查后端/角色准入、继承、权限、资源、端口与预算；依赖必须已发布且摘要精确匹配。它不使用项目授权，也不代表执行批准；发布后须用显式授权预览整条链。原摘要不符或当前准入失败会被拒绝；同版本不能发布不同内容，原版本保持不变。检查不预留版本，并发发布仍可能导致版本冲突；完全相同的发布请求可重试。

HTTP 接口 `POST /api/workflow-definitions/{id}/{version}/revisions/check` 与 `/api/workflow-definitions/{id}/{version}/revisions` 分别用于检查与发布，请求体为 `{"base_digest": "原包的64位小写摘要", "definition": {完整的新正文}}`。CLI 与 HTTP 共用候选摘要及既有校验，均不启动模型、服务或任务。

### 针对所选根评估草稿影响

发布共享工作流修订前，在 `ergora workflow plumbing revise` 的 `--check` 或 `--preview-resources` 模式下传入 `--impact ./selected-roots.json`（HTTP 检查或资源预览路由中传入 `impact` 字段）。提供最多 16 个已发布的精确根引用及各自授权；例如使用跨端发布器或所选 MoE 发布器返回的根与待核验授权：

```json
{
  "schema_version": 1,
  "roots": [{
    "ref": {"kind": "workflow", "id": "ergora-cross-end-template", "version": "1.0.0", "digest": "ROOT_DIGEST"},
    "grant": {
      "schema_version": 1,
      "permissions": {"read": ["workspace", "definitions"], "write": ["workspace"], "shell": true, "network": []},
      "limits": {"depth": 8, "instances": 128, "concurrency": 4, "material_bytes": 262144}
    }
  }]
}
```

报告将已检查的草稿摘要绑定到所选精确根与授权，把每个经校验的基线与“在旧精确引用处代入草稿”的投影进行对比。不可用输入标记为 `unverified`，不包含基准的根标记为 `unaffected`；报告仅覆盖所选根。请查看依赖优先的父级清单以定位每处固定引用和受影响位置。只有直接替换项具有新精确摘要；父级版本与摘要来自后续显式修订，这也会影响最终渲染的来源字节。

每个叶列出内联资源字节与渲染计费（分隔符计入紧随其后的资源）。每个作用域给出观察到的材料字节、未变上限与剩余字节。发生失败时编译器在原检查点停止，未完成作用域给出部分计费；材料超限报告包含首个超限作用域与所尝试的叶。若分析受阻或未验证，CLI 返回退出码 1，同时仍输出 JSON 报告。

即便基线命中材料上限，报告仍会在同一上限下检查草稿；仅当两次遍历均完成时才可比较总计费。受影响路径保留经验证的替换位点；叶覆盖率标注已测叶、已尝试叶以及投影未能触达的已知草稿叶。缺失路径仅在完整遍历后才确认不存在，否则保持未验证状态。

发布目标版本仍使用常规的候选接受命令；该报告不创建已存版本、父级修订、标准组合预览或 manifest。当草稿通过自身检查但某个所选父投影失败时，资源预览仍可返回精确候选令牌。仅在核验建议引用链及其实际授权后再发布新根。

资源操作遵循与[Agent 资源修订](../resources.md#修订完整资源文件)相同的合同。准备 `resource-changes/changes.json`、`files/<包相对路径>` 与完整 `new-workflow.json`（新声明填入合法占位摘要），先预览、审阅并将建议正文保存到 `new-workflow.json`，再显式接受、检查并发布：

```bash
ergora workflow plumbing revise kernel-delivery 1.0.0 --base-digest BASE_DIGEST --document ./new-workflow.json --resources ./resource-changes --preview-resources > resource-preview.json
ergora workflow plumbing revise kernel-delivery 1.0.0 --base-digest BASE_DIGEST --document ./new-workflow.json --resources ./resource-changes --accept-candidate ./resource-preview.json --check
ergora workflow plumbing revise kernel-delivery 1.0.0 --base-digest BASE_DIGEST --document ./new-workflow.json --resources ./resource-changes --accept-candidate ./resource-preview.json
ergora workflow plumbing file kernel-delivery 1.0.0 instructions.md --base-digest BASE_DIGEST --offset 0 --limit 65536
```

显式操作在同一包内派生二进制附件、完整 Skill 树、可执行位与空目录，未改内容原样保留。文件名取自原包 `show` 响应的 `files`；窗口以 base64 返回，须按 `next_offset` 连续读取并合并全部字节。HTTP 入口为 `POST /api/workflow-definitions/{id}/{version}/revisions/preview-resources` 与 `/files/read`，请求结构及最终 `resource_changes`/`accepted_candidate` 字段与 Agent 一致。预览、检查与发布均执行完整递归准入；历史文件读取不要求后端当前可用。完整候选接受同时绑定普通附件与全部目录，正文或操作变化须重新预览；预览不提升权限也不批准执行。页面“资源与附件编辑”支持完整读取/上传文件、暂存操作与显式采用资源摘要，大变更请用 CLI 或完整导出编辑；详见[在页面修订工作流资源](#在页面修订工作流资源)。

父/子可联合规划提权或追加资源：先发布新的子定义版本，逐层更新父引用与权限，发布新根，再用新项目授权检查整条链。仅改子级或根仍超出项目上限都会失败。单定义导入原子发布完整对象与索引，精确递归引用固定完整根修订；不提供跨定义事务或项目采用。旧根与旧版本保留原内容，不自动替换为新活动头。

联合修订不是跨库原子事务。若中途中断或父级校验失败，先前发布的独立子版本仍可见；旧根、冻结 manifest、任务输入与批准保持其精确引用。修复后从尚未完成的父级继续，切勿自动替换为“最新版本”。

### 沿完整依赖链发布资源修订

修订 `ergora-measurement-reviewer` 时，使用发布回执中的版本与摘要更新两个优化工作流中的固定引用。

1. 从旧根先保存完整 manifest 与所需叶输入，保留原版本作为对照。各层添加材料时保留既有 `resources`；Skill 须包含入口文件、全部引用文件及必要空目录，普通未声明附件也可留在包内。
2. 从 Agent 起步，逐一提高改动包的版本并按上述资源预览、显式接受、检查与发布流程操作。在父级将 `nodes[].ref` 更新为刚发布子级的完整 `kind/id/version/digest`，再发布父级，最后发布根。检查会拒绝未发布依赖或摘要不匹配；切勿编造预测摘要或修改旧索引。
3. 完整 `export` 每个包，并在接收库按先依赖后父级的顺序导入。仅复制根包无法构成完整组合；若需一步分享，请对新根执行 `prepare-manifest` 并分享整个目录。
4. 用显式授权预览新根，核对目标叶的完整祖先来源、原有及新增材料、权限链与预算，再从新 manifest 准备新输入。已冻结的旧输入仍指向旧材料，发布新根不会更新它。

资源修订不自动为项目采用定义、不提权也不执行任务。训练模板保留其提案与材料审查入口；真实训练与采用须通过各自的实验门禁。

### 从已发布替换版本准备父级草稿

发布已编辑的 Agent 与 Workflow 定义后，运行 `ergora workflow plumbing plan-revisions selection.json`。文件使用 `schema_version: 1`：`roots` 填入与影响预览相同的精确引用与授权，`replacements` 为每个已编辑定义提供精确 `base` 与 `published` 引用，`versions` 为每个受影响父级提供精确 Workflow `base` 与显式下一 `version`。

计划校验完整父级草稿及带授权的所选根，按依赖顺序为每个父级返回一次原引用、完整新正文与已检查候选摘要。计划只读且不预留版本。按列表顺序保存各项 `definition` 并调用既有 `ergora workflow plumbing revise` 发布；在使用父级草稿前核对实际发布摘要与候选摘要。正文、回执或授权变动后须基于目标精确输入重新生成计划。

### 联合修订父子权限

权限声明归属 Workflow 及其 Agent 节点。以治理组合的结构审查叶为例，需检查四层：`root` → `root/review` → `root/review/structure` → `root/review/structure/review`。大型变更使用同一审查链，训练提案的测量链少一层。仅提高最内层 Agent 节点请求会被所属工作流拒绝；仅发布新子工作流并替换父引用，父工作流仍会拒绝越界子级。

|操作顺序|新修订须显式完成的改动|
|---|---|
|最内层工作流|提高所选 Agent 节点请求及本工作流上限，检查后发布新版本。|
|各层父工作流|引用刚发布子级的精确版本/摘要并提高本父级上限，检查并发布，根最后发布。|
|新根预览|提供覆盖新根的显式授权（旧授权仍会拒绝），核对未选分支、全部祖先材料、预算与端口。|
|实际调用|从新 manifest 准备输入，对所选模式/后端运行 `check-input`；静态声明不新增后端能力。|

例如，可用保留域名 `https://joint-revision.example.invalid` 检验 `network` 集合的完整包含关系；这只验证声明，切勿实际请求该域名。当前公开的 `text-only` 与 `task-mcp` 调用均不支持工具网络请求；即便新根与授权通过静态校验，这两种模式的 `check-input` 与 `run-input` 仍会在登记运行或调用模型前拒绝。其他执行能力需要对应受支持的执行入口与项目授权。

### 重复实例、职责与后端选择

要复用子模板，在父级 `nodes` 中以不同 `id` 引用相同完整 ref，并将所有需要汇合的分支接入显式 `all`。例如 `structure` 与 `structure-extra` 可引用同一结构审查版本，分别生成 `root/review/structure/review` 与 `root/review/structure-extra/review` 两个叶。冻结资产仅保存一份相同定义，但每次引用仍独立计入实例数、完整材料字节与作用域预算，并保留各自结构来源路径。

同一精确子模板的两个实例具有相同内部职责声明。要将其中一个改为建议性审查，须发布新子模板版本并将其 Agent 节点的 `review_requirement` 改为 `advisory`，再由父级引用；Workflow 引用节点没有职责覆盖字段。独立 Agent 定义与逐叶调用覆盖负责后端选择，修改职责不会切换模型。对每个叶分别执行 `check-input --backend codex` 或 `--backend claude-code` 可核验当前配置/模式准入，但既不检查认证与实际推理，也不证明模型错误相互独立。

工作流库保存在 State 的 `workflow-definitions/index.json` 与 `objects/<digest>/`，独立于 Agent 库但共享 `definition_bundles` 代码，沿用既有 `ERGORA_HOME`、`--home` 与平台默认目录，不新增数据库表。`export` 仅导出当前包；分享完整组合须按依赖顺序分享并导入每个引用包，单个根包并非自包含发行。

既有[完整离线备份](../../install/upgrades.md#升级与持久数据)同时保存两个定义库。校验同时检查索引、对象以及递归工作流引用、资源、图与静态合同；恢复仍要求原平台、原 State 路径与停止所有写入者，库损坏绝不会自动覆盖为新证据。使用[工作流组合](compose.md)冻结正式组合，在完整 manifest 中选择原生实例、[审查端口](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/zh-CN/definitions/workflows/contracts.md#正式只读审查的数据端口)与[原工作单元](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/zh-CN/definitions/workflows/contracts.md#专长写者与原工作单元)。正式批准与候选证据保留原所有者。列表中标注的 `runtime_supported` 仅表示静态形状支持，不证明后端或服务可用。

历史 `show`/`list`/`export` 与备份/恢复不要求引用后端仍留在当前目录中，仍会检查完整静态结构与内容。新的 `import`（包括重复导入相同内容）与 `preview` 额外校验每份 Agent 定义的当前角色/后端合同，不会因先前导入过而跳过准入。单包 `check` 仅校验本地图与资源而不访问依赖库。历史可读性与当前可用性的区别见[历史资产与当前准入](../agents.md#历史资产与当前准入)。

## 在页面修订工作流

在“Agent 与组合库”中选择精确工作流版本。字段表单支持修改新版本、描述、根输入/输出、权限与预算；“编辑实例”可选中 Agent、子工作流或 all-join，修改精确引用、角色、审查职责、前序依赖、输入绑定与实例权限。修改 Agent 后端请求须在其独立定义中进行，再将此处的引用更新为已发布的新版本/摘要。旧 v1 不会自动升级为 v2；复杂正文仍可在 JSON/YAML 中显式编辑。

新增实例后选中它并补全实际端口、依赖与权限。重命名会同步依赖与具名绑定；删除实例后须修正剩余端口引用。中间正文可暂时不满足执行合同，原文入口始终可用于修复；完整图有效性、祖先权限、资源冲突与预算由原库的“检查定义候选”和发布校验裁定。

按“应用字段文本”或应用 JSON/YAML → “检查定义候选” → “发布新定义版本”推进。三份编辑缓冲、原文同步确认、有界历史、恢复与下载规则与[在控制台编辑专长 Agent](../agents.md#在控制台编辑专长-agent)一致。页面不提供跨库事务：先发布 Agent/子工作流，再更新发布父级，最后发布新根。父级失败不会撤销已发布子版本、改变旧根或影响在途任务。

创建新模板时，在库中选择“新建模板”并选定精确起点图（可用预设或已保存的准确工作流），填写目标 ID 与版本即可打开独立草稿；再次选择同一起点与目标可继续该草稿。若要将已编辑的图另存为不同模板 ID，选择“设置另存目标”，检查候选后再选“另存为模板”发布。打开精确已保存版本即可预览或冻结完整 manifest。CLI 使用 `ergora workflow plumbing revise`，在草稿中填入目标 `id`/`version`，并以原 ID、版本与摘要为基准。图保存复用定义库；正式任务创建会独立检查所选执行路由。

按需为图添加每个可复用步骤的精确已发布子工作流（例如源码分析图可将已发布的盘点工作流作为前驱并保留自身分析与汇合）。执行路由会校验最终图；候选集成、可信检查与批准继续遵循各自正式执行合同。

定义库页面不持有项目授权，保存根权限不构成批准；发布后须用显式授权预览并冻结任务。正式任务交接的实现范围见下方[查看已发布的嵌套关系图](#查看已发布的嵌套关系图)。

### 查看已发布的嵌套关系图

选择精确工作流版本、确认“静态预览上限 JSON”后点击“预览完整组合”。嵌套框表示结构父子关系，虚线箭头表示前序依赖，蓝色实线与具名输入/输出端口表示数据绑定。数据边既不传递 Skill 也不授予权限，关系图不表示 Agent 已运行。重复引用的子模板仍以不同完整实例路径展示。

点击图中实例或使用实例表中支持键盘的按钮，可查看完整权限、预算/用量、端口、职责与后端请求。Agent 详情包含所有祖先资源与完整提示正文，专长仅取自该精确 Agent 版本。点击“打开所选精确定义”修改独立定义；点击“打开结构父定义”编辑实例权限、依赖、绑定及 join。跳转保留原编辑缓冲，不自动发布或采用新版本。

关系图始终来自标注的**已发布版本与预览摘要**，不包含未发布正文或资源草稿。拖动、缩放、“定位所选实例”与“重排组合图”仅改变显示；标签页按控制目录与精确根版本保留布局，刷新后重新排布。更改授权会清除旧图并要求重新显式预览。若图形组件加载失败，实例表与完整详情仍可用，“依赖与具名数据关系”提供文本表格。完整数据可下载为 `composition-preview.json`。

在实例表点击“折叠 FULL_PATH”，或选中子工作流后点击“折叠所选子工作流”。每个实例独立折叠，相同引用的其他实例不受影响，根保持展开。折叠/展开按原层级重排视图，隐藏组内节点/边并保留完整实例/关系表。跨组边标注为“摘要”并保留原类型与具名绑定，点击边或关系表 ID 可查看完整原端点。折叠框不引入执行或继承关系。“展开所有子工作流”清除全部折叠状态。

“查找实例（路径、职责、专长、后端）”按不区分大小写的字面词项执行全词匹配（如 `reviewer codex` 查找使用 Codex 的审查实例）。专长与声明角色仅来自与完整 ID/版本/摘要匹配的 Agent 索引，元数据缺失会显式报告而不使用最新。搜索高亮匹配项并保留未匹配结构与关系，折叠组内的匹配在其外框标注。“展开祖先并定位”、上一/下一匹配与“定位所选实例”会展开结构祖先并定位原实例；在实例表中选中隐藏叶可直接打开完整详情而不展开。查询、折叠状态、选中项与布局仅存在于当前页会话，按控制目录/完整根引用隔离并在刷新时重置。

### 比较两个已发布组合

1. 在“子工作流精确版本”中选择原根版本；草稿编辑不参与比较。
2. 在“预览整个嵌套组合”中核对“静态预览上限 JSON”，再选择“比较目标（已发布精确版本）”；目标可以是库中任意其他工作流，列表明确展示 ID、版本与摘要，不使用最新。
3. 点击“比较两个已发布版本”。两份精确版本使用同一显式授权分别通过原预览入口；任一版本越权、缺引用或兼容性失败都会展示原拒绝，不会放宽权限或生成部分成功差异。若需更高权限，请审阅并显式修改共享上限后再试。
4. 在“两个已发布组合的精确比较”中查看新增、删除、变更、相同实例计数及逐路径结果。点击完整路径可逐字段比较权限、职责、后端、预算、依赖、具名端口等事实，并展开两份完整原实例读取全部资源、来源与装配提示；表格按钮支持键盘操作。
5. 分别下载前后预览 JSON 以留存完整原件。比较既不发布定义、不应用草稿，也不改变编辑基准；切换根或控制目录会清空当前比较。变更目标或授权须重新显式比较，迟到响应不会恢复旧结果。

对象键顺序不产生差异，数组保留顺序，不因重排权限/依赖声明而推断等价。比较按完整实例路径配对并保留同一精确 Agent/工作流的每个重复实例；改名显示为旧路径删除与新路径新增，不猜测重命名。资源内容身份/顺序、来源/声明与装配提示身份分别展示；仅来源定义版本号变化就可能改变提示摘要与字节用量，不能据此认定 Skill 正文变更。摘要仅反映原预览中的编译事实；请打开精确定义核验 Agent 描述/专长等非预览字段。正式执行交接及其支持合同见[工作流组合](compose.md)。

## 在页面修订工作流资源

在“Agent 与组合库”中选择精确子工作流版本，使用“资源与附件编辑”。完整读取/二进制上传、显式 write/delete/mkdir、差异预览与摘要接受共享[在页面编辑资源与附件](../resources.md#在页面编辑资源与附件)的会话合同。先应用带更高版本和资源声明的正文，再暂存文件操作、预览/接受、检查并显式发布；后续追加从已接受的完整操作集继续，原包与旧 manifest 保持不变。

正文、操作与接受身份共同撤销/重做，未应用草稿独立保留；存在未应用内容或过期摘要接受时禁止发布旧快照。刷新后须重新校验；损坏或超配额缓冲可下载完整工作字节（不含未编辑原包）。HTTP 总请求上限为 4,000,000 字节（含 base64），更大变更请为 `ergora workflow plumbing revise` 传入 `--resources ./resource-changes`。此流程不建立独立服务端草稿库或自动上传会话。当前页面仅修订所选定义；父子联合提权与新根引用仍须各自发布显式新版本。添加 Skill/上下文不会扩大执行权限。

继续阅读：[修订与读取完整定义资源](../resources.md) · [组合与冻结工作流](compose.md)。
