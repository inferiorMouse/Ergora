# 组合与冻结工作流

[English](../../../definitions/workflows/compose.md) · 简体中文 · [文档目录](../../../README.zh-CN.md)

工作流包将精确版本的专家或子工作流组合成有界 DAG。结构审查模板可独立使用，也可将结构、正确性与测试价值模板并行组合并串接执行模板。结构父链决定继承；工作依赖只通过具名端口传递数据。

运行工作流前先编译图并检查所选执行路径。历史开发任务应保留原安装的回执与契约。

编译器默认在每个依赖层内按节点 ID 排序。在工作流中设置 `"ready_order": "declared"` 可让同层节点按 `nodes` 数组的声明顺序排列。冻结的预览会记录该顺序。节点何时可以启动仍由依赖和并发上限决定。

Web 控制台的“Agent 与组合库”复用同一版本库、导入与预览用例，无需先登记项目。选择精确工作流版本，检查由根声明初始化的静态上限后显式预览，即可查看每个实例的结构父链、前序依赖、具名端口、完整资源来源与装配提示；见[在页面浏览与预览定义](#在页面浏览与预览定义)。静态上限不构成项目授权，后端字段仅为请求。页面下载的定义 JSON 与预览 JSON 用于阅读和比较；分享完整资源与精确依赖请使用下文的 `export`、`prepare-manifest` 或[固定当前预览到持久控制目录](#固定当前预览到持久控制目录)。标准正文可在页面[明确修订](revisions.md#在页面修订工作流)；嵌套画布与正式交接见[工作流修订指南](revisions.md#查看已发布的嵌套关系图)。

## 检查选定的执行路由

在定义控制台使用可选的**检查选定执行路由**字段，或向现有预览命令传入 `--admission execution.json`。下例选择独立图路由并提供实际的根端口值与提示容量：

```json
{
  "route": "standalone-graph",
  "project": "my-project",
  "inputs": {"task": "审查原始候选"},
  "max_prompt_bytes": 100000
}
```

```bash
ergora workflow preview structure-review 1.0.0 \
  --grant ./preview-grant.json --admission ./execution.json
```

对于 `standalone-graph`，使用与 `ergora workflow plumbing run` 相同的端口值和上限。同时提供 `manifest` 与 `manifest_digest` 可对照当前预览校验特定冻结目录。可选的 `timeout`、`recoverable`、`pause_before_route` 和 `codex_config` 选择对应图选项。图门禁检查已知后端配置，并编译叶输入直接由根转发的提示；依赖生产者或条件跳过的叶保留其执行期准入检查。报告展示精确静态阻塞点以及已准入叶请求的后端与模式。输出位置、模型认证与后端实时就绪属于实际执行路径。

图预览支持 `use_project_bindings`、`backend_overrides`、`allow_provider_switch` 和 `backend_reason`，使用与图执行相同的选择规则。CLI 预览受阻时输出 JSON 报告并返回退出码 1。

要预览有界的 Python 固定审查跟进，提供包含 `branch`、`manifest`、`manifest_digest` 和 `inputs` 的 `fixed_follow_up`，并选择原 `pause_before_route` 与 `recoverable: true`。预览使用与 `run_graph` 相同的本地准入检查，报告所选分支、manifest 摘要、grant 摘要、inputs 摘要与输出投影。与子实例绑定的错误保留子路径。批准与原 Job 的实时检查仍属于执行所选跟进的步骤。



对于 `single-leaf`，提供 `project`、准备好的输入 `directory` 及其经校验的 `input_digest`。可选的 `mode`、`backend`、`model`、`backend_reason` 和 `codex_config` 复用现有 `check-input` 选项。预览针对该精确输入运行这些本地准入检查。

响应分别展示必需绑定、所选能力与 `runtime_status`。缺少输入字段时报告可能显示 `not_checked`；`not_queried` 表示预览未联系运行中的服务或模型。`composition` 对象保留原精确图与预览摘要；留空该选项则直接返回原图响应。

预览与冻结绑定图及其授权。运行受支持的图时显式使用冻结清单。[当前执行范围](../../architecture/current.md)

## 运行独立工作流图

创建普通本地项目并使用完整 manifest 及其摘要。提供键名与根输入端口完全一致的 JSON 对象；声明了 `task` 的根可使用 `{"task":"阅读提供的结构并总结依赖关系。"}`。

```bash
ergora workflow plumbing run my-project ./complete-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./original-graph-run --max-prompt-bytes 150000 --timeout 300
```

命令在声明的依赖满足且冻结的项目、根及祖先并发上限允许新调用时，调度只读、纯文本 Agent 叶。存在空闲槽位时，后继节点可在无关分支仍在运行时启动。嵌套工作流通过声明端口传递数据。每个 Agent 叶以完整结构化答复作为 `result`，all-join 按精确实例路径映射全部声明前序的输出。

图协调器在启动前将每次原 Agent 尝试及 run ID 记录到 `run.json`，然后再次核对当前停止信号、已完成调用与结果容量。在 Agent 运行器启动前被停止的尝试记录为 `not_dispatched`。整张图共用一个截止时间。默认情况下失败会围栏新派发；全局取消或超时也会围栏派发。围栏生效后，协调器等待原进程所有者回收在途调用。Ctrl+C 通过这些所有者请求取消；Linux/WSL2 上的 SIGTERM 沿同一路径处理。

在所选目录读取 `run.json` 可查看原 manifest、输入、已尝试 Agent run ID 与具名输出。用 `ergora workflow plumbing graph leaf` 读取每个原叶，包括失败或中断图中已完成的叶。整图最多保留 8 MiB 完整校验过的叶结果，最终输出上限也为 8 MiB；超过任一上限会使图失败，同时保留原叶记录。`ergora workflow plumbing run` 要求尚未使用的新目录；失败、取消或超时的图返回非零退出码。

在图中读取 Python 评审热点时，声明能力为 `review.hotspots` 的 `tool` 节点，将其 `request` 端口绑定到根输入，并传入 `ergora review prepare` 返回的绝对 `directory` 与 `packet_sha256`。启动 `workflow plumbing run` 时传入 `--allow-tool review.hotspots`。`result` 端口返回与 `ergora review hotspots` 相同的有界报告，`authority_effect` 为 `none`。评审包移走后仍可用 `ergora workflow plumbing graph inspect` 核对原始已保存报告。工具节点走未启用 `--recoverable` 的独立图路径。 [ForgeKernel 能力](../../agents/forgekernel.md#在工作流中生成候选)

### 在声明的分支失败后继续独立工作

仅使用 Agent、子工作流与 all-join 且不含 FlowMap 门控的独立 Workflow 根可包含以下声明。示例中根有直接 Agent `dependency`，以及依赖它的 all-join 输出 `review`；其余根输出 `structure` 为必需项。

```json
{
  "completion": {
    "continue_after_failure": ["dependency"],
    "optional_outputs": ["review"]
  }
}
```

对具名 Agent，协调器在核实其原进程正常退出且退出码在 1 至 255 之间后可以继续；失败尝试保留在记录中，退出码与原运行摘要记入 `original_failure`。对该 Agent 的硬依赖会阻塞消费者，独立分支在原截止时间内收尾。其他失败（包括无效结果或无法确认原身份）仍会围栏新工作；STOP 与到期适用于整张图。

若所有必需输出均可用，图返回 `succeeded` 并发布每个可用的具名输出。被原失败阻塞的可选端口不出现在 `outputs` 中，其生产者与失败实例列在 `unavailable_outputs` 中。本例中 `structure` 可用而配对的 `review` 未完成。若 `review` 是必需端口，图返回 `failed`，但原结构结果仍可按其 Agent run ID 读取。正式审查沿用其候选绑定的职责；详见[工作流合同](contracts.md#静态必需与建议审查声明)。

### 观察原图运行

运行中断或回复丢失后，使用原控制目录、项目、运行目录和 manifest 摘要进行只读检查。命令以只读模式打开现有控制数据库；SQLite 在共享读取期间可能创建或更新 WAL 协调边车文件，但命令不会向项目记录或图回执写入数据，也不会迁移数据库。

```bash
ergora --home ROOT workflow plumbing graph inspect PROJECT DIRECTORY --manifest-digest SHA256
```

读取器校验冻结 manifest，并按预留顺序报告根身份、已保存的 `run.json` 状态与摘要、记录的输出端口名以及 Agent 尝试。每条尝试包含预留输入身份以及对原 Agent 运行、输入、提示与结果的独立观察（例如已保存的 `attempted` 条目可能对应已观察到的 `succeeded` Agent 运行，而图回执仍为 `incomplete`）。对省略的可选输出，读取器对照冻结依赖图检查生产者与已记录失败，报告原尝试是否佐证原因。完整结果正文请按原 Agent run ID 读取；见[叶调用指南](leaf-calls.md#按精确-id-读取原组合运行)。

在 `route_decisions` 中，`corroborated` 的自动选择匹配冻结分支列表与原分析器的经校验结果；经佐证的监督选择还会对照该建议与检查点核对原操作员决定。对 `verify-evidence`，报告展示图记录的定位器与证据状态，原原生回执标记为 `not_queried`。逐叶的 `original_run.process_start` 展示原 Agent 运行的历史直接子进程观察；图级 `process_start` 与 `stop_and_cleanup` 报告 `unknown`。检查仅用于观察；当更多证据可用时使用相同标识重复读取。

对可恢复运行，`recovery.authorization.state: corroborated` 表示保存的授权与所选图、原目录、控制目录及锁文件身份一致。`recovery` 段还报告原/当前项目修订、时钟与停止观察，以及已保存的终态。无效时钟数据报告 `recovery.clock.state: invalid`，无法比较当前启动周期时报告 `unknown`。即使无法比较启动周期、已到期或已完成，有效的已保存证据仍可读取。

`recovery.fixed_check` 检查本地尝试与完成见证身份，并报告已保存的 `read_cutoff`。若协调器在无锁读取的两次观察之间推进，其 `recorded_complete` 状态可能与捕获的 `attempted` 进度同时出现。原原生回执为 `not_queried`，`recovery.owner_activity` 保持 `unknown`。`workflow plumbing graph recover` 会在原锁保护下重新检查准入；见[恢复中断的图](#恢复中断的图)。

### 恢复中断的图

在 Linux/WSL2 上首次启动时传入 `--recoverable`。该模式支持只读纯文本 Agent 叶、嵌套工作流、all-join、类型化 `choose-agent` 路由以及[固定检查门控审查图](#恢复固定检查门控的审查)。使用 manifest 中的后端绑定并省略 `--codex-config`。首次启动会保存原图输入、manifest 与同启动周期预算，并持有协调器锁。

```bash
ergora workflow plumbing run PROJECT ./complete-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./original-graph-run --max-prompt-bytes 150000 \
  --timeout 300 --recoverable
```

若协调器中断并留下 `incomplete` 状态，先检查原目录，再用相同的控制目录、项目、目录与 manifest 摘要继续；见[观察原图运行](#观察原图运行)。

```bash
ergora workflow plumbing graph recover PROJECT ./original-graph-run --manifest-digest MANIFEST_DIGEST
```

恢复先获取原协调器锁并校验控制目录，再以可写方式打开 State。它会核对已保存的项目修订、manifest、输入、剩余预算与原叶证据，并将每项预留与持久的发送前记录相互佐证。已验证成功的叶输出由其原尝试和 Agent run ID 重建。对[声明的分支失败](#在声明的分支失败后继续独立工作)，恢复对照原运行、输入与提示核验预留叶，并在图已观察到失败时比对记录摘要。只有此前未预留的叶可以启动，原截止时间与结果上限仍生效。

对自动 `choose-agent` 路由，恢复从分析器经校验的原结果推导所选分支或 `none`；对[监督路由](#决定是否采用建议的后续专家)，还会核验原检查点并应用已保存的操作员决定。任何不匹配都会阻止恢复。恢复会在准备或派发所选分支前保存有效决定；若依赖工作已被准备或预留但缺少决定，恢复会被阻止。条件分支仅在被选中且此前未预留时才可启动；all-join 保留未选分支的跳过状态。详见[条件 Agent 路由合同](contracts.md#条件-agent-路由)。

命令会拒绝仍在运行中的协调器、已终态或已显式停止的图、已过期或无效的原时钟，以及存在未决或不一致证据的预留叶。请保留原目录与 ID 用于回读。

### 决定是否采用建议的后续专家

在 Linux/WSL2 上，向原 `ergora workflow plumbing run --recoverable` 命令添加 `--pause-before-route root/choose`，使用冻结图中某个 `choose-agent` 节点的精确实例路径。当分析器建议启动某位专家时，图会暂停该路由，同时在原权限、并发与截止时间下继续运行独立工作；可运行工作收尾后以退出码 0 返回 `awaiting_route_decision`。若分析器建议 `none`，选择器自动完成。

用 `workflow plumbing graph inspect` 获取 `recovery.route_checkpoint.sha256` 与原建议，按原 run ID 读取分析器结果后，在原图上记录决定：

```bash
ergora workflow plumbing graph recover PROJECT ./original-graph-run --manifest-digest MANIFEST_SHA256 \
  --route-checkpoint CHECKPOINT_SHA256 --route-action follow-up
```

选择 `follow-up` 采用原建议，选择 `finish` 跳过条件专家；若改选检查点 `eligible` 列表中的其他冻结专家，使用 `--route-action select --route-branch root/structure`。固定的固定检查审查子图仍要求原建议与 `follow-up`。决定沿用原项目、manifest、输入、权限与截止时间；等待期间原时钟持续计时。

回复丢失后先检查原目录。只要原图仍可恢复，`awaiting` 检查点接受相同的动作、分支（若选中）与摘要。`decided` 检查点携带已保存的动作与摘要；若原图仍可恢复，普通 `workflow plumbing graph recover` 可继续恢复该动作。终态图继续通过 `workflow plumbing graph inspect` 读取。

对于有界的 Python 跟进，先从 `ergora.agents.workflows.graph_inputs` 导入 `PinnedFixedReview`，再在初次准入时向 `ergora.agents.workflows.graphs.run_graph` 传入 `fixed_follow_up=PinnedFixedReview(branch, manifest, manifest_digest, inputs)`，并配合 `recoverable=True` 与原 `pause_before_route` 实例。选择一个预声明分支、一个精确的固定检查审查 manifest 及其匹配的 `task` 与 `check` 输入；该检查必须已有通过的原回执。同一监督者决定在原授权、截止时间与停止权威下选择该子图。恢复原父图即可找回经佐证的终态子图及其具名输出；用 `workflow plumbing graph inspect` 读取子回执、编译后的输出投影与原 Agent 尝试。已核验的终态失败保留状态，未完成子图保持未决。

#### 确认一次打包咨询

结合 `--manifest-digest`、`--recoverable` 与指向原路由实例的 `--pause-before-route` 使用 `--packaging-consultation`。自定义只读图在根下选择请求方和接收方两个 reviewer 叶节点，以及单分支的 `choose-agent`。请求方直接读取根 `task`。路由读取请求方的原 `result`，接收方依赖请求方及路由，读取权限不得超出请求方。根任务以字符串提供原 `input_id`、`candidate_id`、`candidate_import` 与 `pyproject_excerpt`。接收方获得经授权的固定问题与有界证据。

通过 `workflow plumbing graph recover` 批准原路由检查点。图对照冻结问题核验请求并确认原输入、提示与结果，再记录请求并预留专家；专家接收所选字段与稳定请求 ID。图确认匹配的原专家证据并记录决定后，才使依赖输出可用。在 `workflow plumbing graph inspect` 的 `packaging_consultation` 中可连同原叶回执一并读取发出的请求与已核验的答复决定。若已完成图的答复回执缺失，检查会将咨询报告为缺失，同时仍展示历史图与叶结果。原专家结果也可通过 `workflow plumbing graph leaf` 读取。原图截止时间与 STOP 覆盖请求、专家与依赖输出。

### 读取原始固定验证证据

对于包含 `verify-evidence` 节点的 Workflow 图，使用已登记项目运行同一命令，并通过声明的根输入提供原固定验证定位器，填入原 verify 作业的 Activity 调度事件 ID、候选 SHA 与回执 SHA256。下例假定图声明了 `source` 端口；见[读取原作业回执与文本证据](../../development/run-and-recover.md)。

```json
{
  "source": {
    "task_id": "TASK_ID",
    "run_id": "RUN_ID",
    "event_id": 42,
    "candidate_sha": "CANDIDATE_SHA",
    "receipt_sha256": "RECEIPT_SHA256"
  }
}
```

将占位符和示例事件 ID 替换为原运行的实际值。读取需要该项目的原 Linux/WSL2 参考安装、Temporal 历史与作业文件。一次候选证据读取可在原图截止时间内与依赖就绪的 Agent 调用并行等待。协调器先记录经核验的证据再将其输出到 `result` 端口；停止时会等待原读取器收尾再返回。图回执在 `verification_reads` 中记录每个原定位器及读取结果。正式验证、批准与候选发布继续由原所有者负责；节点与端口合同见[原始固定验证证据](contracts.md#原始固定验证证据)。

### 用已完成的固定检查门控建议性审查

在 Linux/WSL2 上，创建一个只读子工作流，包含直接读取根 `task` 的单个 `reviewer`（此例命名为 `review`），并通过单成员 all-join 暴露 `result`。导入子工作流，在以下根片段中填入回执中的准确 ID、版本与摘要，以及根自身的身份、说明、资源、只读权限与上限。

```json
{
  "schema_version": 1,
  "inputs": ["task", "check"],
  "outputs": {
    "proof": {"node": "verify", "output": "result"},
    "result": {"node": "correctness", "output": "result"}
  },
  "nodes": [
    {"id": "verify", "operation": "verify-fixed-check", "depends_on": [],
     "inputs": {"source": {"input": "check"}}},
    {"id": "correctness", "ref": {
       "kind": "workflow", "id": "CHILD_WORKFLOW_ID", "version": "CHILD_VERSION",
       "digest": "CHILD_DIGEST"
     }, "depends_on": ["verify"], "inputs": {"task": {"input": "task"}}}
  ]
}
```

使用该门控 manifest 的精确路径与摘要、叶 `root/correctness/review` 以及已导出候选的本地审查包授权固定检查，通过 `ergora workflow plumbing candidate-check authorize` 与已登记执行器单独运行。用同一审查包和 manifest 准备图任务，再按操作 ID 读取原检查状态；见[运行已登记固定检查](../../development/run-and-recover.md)。

```bash
ergora review manual prepare-graph-task ./review-packet --source-sha256 PACKET_SHA256 \
  --manifest ./gated-review-manifest --manifest-digest MANIFEST_DIGEST > ./review-task.json
ergora workflow plumbing candidate-check status PROJECT OPERATION_ID > ./fixed-check-status.json
```

创建恰好包含两个字段的 `graph-inputs.json`：将返回的 `task` 对象原样写入 `task`；在 `check` 中复制检查状态的原 `operation_id`、`request_file_sha256`、`job_sha256` 与 `candidate_sha`。对于已完成检查，要求 `succeeded`、`cleanup_confirmed: true` 且 `stop_requested: false`，并填入精确的 `receipt_sha256` 与 `fixed_results_sha256`。

对于处于 `queued` 或 `attempted` 状态的已授权检查，使用同一 `check` 对象的等待形式，以 1 至 3600 的整数 `wait_seconds` 替代两个终态摘要：

```json
{
  "operation_id": "OPERATION_ID",
  "request_file_sha256": "REQUEST_FILE_SHA256",
  "job_sha256": "JOB_SHA256",
  "candidate_sha": "CANDIDATE_SHA",
  "wait_seconds": 120
}
```

已登记执行器监听器运行原 Job，门控在原图截止时间与请求等待窗口的较早者前持续观察。该 Job 保留原授权、尝试与时钟；若要停止它，须使用原操作 ID、Job 摘要和 `--confirm` 显式调用 `task candidate-check-stop`。

```bash
ergora workflow plumbing run PROJECT ./gated-review-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./gated-review-run --max-prompt-bytes 1000000 --timeout 300
```

门控对照精确候选、回执、已授权项目修订、manifest、叶以及从保存审查包重建的任务校验原终态证明。超时、停止、未知结果以及缺失或不匹配证据都会阻塞审查者。图的 `proof` 输出记录已核验的回执与固定结果摘要以及审查输入身份；独立的 `result` 输出承载对未改任务的单次建议性审查。用 `ergora workflow plumbing graph leaf` 检查其保存的 Agent 证据。检查启动与恢复权仍归原检查所有者；见[观察原图运行](#观察原图运行)。

#### 恢复固定检查门控的审查

使用上述精确门控 manifest 并以 `--recoverable` 启动，提供含两个终态摘要的已完成 `check` 对象或已授权 Job 的等待定位器。若协调器丢失，可在满足以下条件时于同一控制目录与运行目录中恢复：

```bash
ergora workflow plumbing graph recover PROJECT ./gated-review-run --manifest-digest MANIFEST_DIGEST
```

若已保存通过证明，恢复会在首次门控观察记录的截止时间与原图截止时间约束下，通过原原生读取器重新校验原 Job、回执、报告、已确认清理以及它们与已授权项目修订、候选、审查包、manifest 与审查任务的绑定。随后未预留的审查者可在剩余原图预算内启动；此前已预留的审查者则须有经校验成功的原结果。

若该证明来自等待过程，恢复会使用同一 Job 的已完成查询，并固定到证明中捕获的回执与报告摘要；图保留原等待定位器与已保存的 `proof` 值。

原生证明读取器可能在协调器退出后继续存活并持有原图锁，此时恢复可能在该读取器退出前被拒绝，且原截止时间仍然有效。若图进度仍显示 `attempted`，仅当不存在已准备的依赖输入或预留时，恢复才可依据匹配的持久完成见证进行对账。

未完成的等待可在 `workflow plumbing graph recover` 获取原锁后继续。原持久等待尝试必须匹配已保存的 `attempted` 进度，且目录中不得存在完成记录、已准备的依赖输入或预留。恢复在首次观察截止时间与原图截止时间约束下以只读方式观察同一已授权 Job，并在准备审查者前持久记录通过证明。缺失或不匹配的尝试、部分或不匹配的证明、停止或截止时间到期均会阻塞恢复。

原执行器保留固定检查 Job 的执行、停止与清理权。正式 `verify-evidence` 使用普通独立执行。见[观察原图运行](#观察原图运行)。

### 选择后续 Agent

在 ID 为 `conditional-review`、版本为 `1.0.0` 的 `workflow.json`（`schema_version: 1`）中使用以下片段，并保留常规根描述、资源、只读权限与上限。将每个示例 `ref` 替换为已导入 Agent 的精确 ID、版本与包摘要；在分析器指令中说明如何在 `artifacts.route` 中选择 `structure`、`dependency` 或 `none`。两位审查者均以根任务为输入。见[创建与修改 Agent 定义](../agents.md#创建与修改定义) · [条件 Agent 路由合同](contracts.md#条件-agent-路由)。

```json
{
  "schema_version": 1,
  "inputs": ["task"],
  "outputs": {"findings": {"node": "gather", "output": "result"}},
  "nodes": [
    {
      "id": "analyze", "depends_on": [],
      "ref": {"kind": "agent", "id": "route-analyzer", "version": "1.0.0", "digest": "ANALYZER_DIGEST"},
      "role": "inspector", "permissions": {"read": ["definitions"], "write": [], "shell": false, "network": []},
      "inputs": {"task": {"input": "task"}}
    },
    {
      "id": "select", "operation": "choose-agent", "depends_on": ["analyze"],
      "inputs": {"source": {"node": "analyze", "output": "result"}},
      "branches": ["structure", "dependency"]
    },
    {
      "id": "structure", "depends_on": ["select"],
      "ref": {"kind": "agent", "id": "structure-reviewer", "version": "1.0.0", "digest": "STRUCTURE_DIGEST"},
      "role": "reviewer", "review_requirement": "required",
      "permissions": {"read": ["definitions"], "write": [], "shell": false, "network": []},
      "inputs": {"task": {"input": "task"}}
    },
    {
      "id": "dependency", "depends_on": ["select"],
      "ref": {"kind": "agent", "id": "dependency-reviewer", "version": "1.0.0", "digest": "DEPENDENCY_DIGEST"},
      "role": "reviewer", "review_requirement": "required",
      "permissions": {"read": ["definitions"], "write": [], "shell": false, "network": []},
      "inputs": {"task": {"input": "task"}}
    },
    {"id": "gather", "join": "all", "depends_on": ["structure", "dependency"]}
  ]
}
```

在 `./preview-grant.json` 中提供预览授权后，导入、预览精确定义并冻结完整 manifest，将 `verify-manifest` 返回的 `digest` 填入 `MANIFEST_DIGEST`，并在 `./graph-inputs.json` 中于 `"task"` 键下提供任务正文：

```bash
ergora workflow import ./conditional-review
ergora workflow preview conditional-review 1.0.0 --grant ./preview-grant.json
ergora workflow plumbing prepare-manifest conditional-review 1.0.0 --grant ./preview-grant.json --directory ./conditional-review-manifest
ergora workflow plumbing verify-manifest ./conditional-review-manifest
ergora workflow plumbing run my-project ./conditional-review-manifest --manifest-digest MANIFEST_DIGEST \
  --inputs ./graph-inputs.json --directory ./conditional-review-run --max-prompt-bytes 150000 --timeout 300
```

在原 `run.json` 中读取 `route_decisions` 与汇合后的 `findings`；`none` 决定将两条分支均标记为跳过。此操作通过独立图路由执行；详见[条件 Agent 路由合同](contracts.md#条件-agent-路由)。

## 使用内置领域组合

安装或锁定前请运行 `ergora workflow presets`，确认当前包提供的工作流根与准确版本。`install-preset` 按依赖顺序导入完整包。相同内容可重复导入，同一版本的不同内容会被拒绝。保存安装回执中的 `root.id`、`root.version` 与 `root.digest`。

|预设|工作流根 ID|用途|
|---|---|---|
| `evidence-report` | `ergora-evidence-report` | 只读报告作者 |
| `engineering-review` | `ergora-orthogonal-review` | 四维独立审查 |
| `template-forge` | `ergora-template-forge` | 模板编写与审计 |
| `ergora-design-council` | `ergora-design-council` | [独立设计提案](../../delivery/bundled-presets.md#可选设计评议) |
| `training-optimization-loop` | `ergora-training-optimization-loop` | 规划、实验与审查 |
| `training-optimization-fork` | `ergora-training-optimization-fork` | 盲提案与校准 |
| `dev-loop` | `ergora-dev-loop` | 开发闭环 |
| `troubleshoot-loop` | `ergora-troubleshoot-loop` | 先诊断再开发 |

分别替换两个 `<version>`。工作流版本取自 `ergora workflow presets` 或安装回执的 `root.version`，Agent 版本取自同一回执 `agents` 中对应 ID 的 `version`。

```bash
ergora workflow presets
ergora workflow install-preset engineering-review
ergora workflow show ergora-orthogonal-review '<version>' --material
ergora workflow agents show ergora-architecture-reviewer '<version>' --material
```

导入后可按[完整清单流程](#保存和分享完整组合)预览并冻结选定工作流，或用 `workflow plumbing lock --preset` 锁定依赖，再用 `workflow plumbing sync` 在其他环境导入完整闭包。两个报告作者从共享库取得同一 Skill，冻结包各自保留完整资源及摘要。预训练和后训练领域 Skill 可按需加入[自定义审查定义](../../review/training.md)。

用 `ergora workflow presets` 列出当前可安装的工作流。

## 运行示例

先按[Linux 安装指南](../../install/linux.md)安装基础 Ergora；以下命令不要求模型凭据、Web、工单或 Temporal 服务。示例文件位于仓库 [examples/composition](../../../../examples/composition/README.md)。在仓库根目录执行，先导入依赖再导入引用它的工作流：

```bash
ergora workflow agents import examples/agents/kernel-implementer
ergora workflow agents import examples/agents/architecture-reviewer
ergora workflow agents import examples/composition/agents/correctness-reviewer
ergora workflow agents import examples/composition/agents/test-value-reviewer
ergora workflow plumbing check examples/composition/parallel-review --material
ergora workflow import examples/composition/structure-review
ergora workflow import examples/composition/correctness-review
ergora workflow import examples/composition/test-value-review
ergora workflow import examples/composition/parallel-review
ergora workflow import examples/composition/kernel-delivery
ergora workflow list
ergora workflow show kernel-delivery 1.0.0 --material
ergora workflow preview kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json
ergora workflow export kernel-delivery 1.0.0 ./shared-kernel-delivery
```

`check` 校验单个包的 schema、资源、路径和本地图，不解析库依赖也不创建 State。`import` 同时解析完整依赖树并校验端口、继承、权限与本定义预算；引用缺失或摘要漂移会失败。`preview` 额外应用显式提供的项目授权上限，读取库但不创建或迁移 State。`show` 展示本包材料；预览中的叶 `resources` 与 `prompt` 才包含整条祖先链的完整静态材料。

示例展开为 10 个实例：一个根、一个实现 Agent、一个总审查工作流、三个审查子工作流、三个审查 Agent 与一个 all-join。`root/implement` 先于 `root/review` 完成；总审查内三支就绪分支可并行，`root/review/gather` 等待三支全部完成。重复引用同一子工作流会产生路径不同的实例。

示例 Agent 使用 Codex 与 Claude Code；预览仅展示请求的后端，不检查安装或认证，也不承诺模型质量或错误独立性。持久切换后端须创建新 Agent 版本并沿链更新引用；单叶调用也支持显式记录的本次覆盖。项目角色调用见[Agent 后端指南](../../agents/backends.md)。

## 保存和分享完整组合

导入示例后，可将根工作流及所有递归依赖一并保存：

```bash
ergora workflow plumbing prepare-manifest kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json --directory ./kernel-delivery-manifest
ergora workflow plumbing verify-manifest ./kernel-delivery-manifest
ergora workflow plumbing verify-manifest ./kernel-delivery-manifest --material
```

分享整个输出目录后，接收方仅需安装基础 Ergora 即可运行 `verify-manifest`，无需预先导入同一组定义、创建项目或启动服务。包内 `manifest.json` 记录根精确版本、所供授权与完整图摘要；`composition.json` 保存全部稳定实例、具名端口、依赖/汇合关系、祖先资源来源、完整静态提示、权限与预算；`assets/` 携带每份精确引用的定义、Skill 目录与上下文。重复引用仅复制一份定义，实例状态仍按路径区分。

核验会从包内资源重建完整图并逐字节核对身份，拒绝缺失、修改或多余文件及未引用定义，且不依赖原库位置或当前后端目录。新准备仍校验当前定义准入且不覆盖已有目录，与单叶输入共享完整资产/容量校验与原子发布，显式拒绝超过 10 MB 或 500 文件的完整包。

要使用其中的叶，准备 UTF-8 任务文件后直接从完整包生成输入：

```bash
ergora workflow plumbing prepare-from-manifest ./kernel-delivery-manifest root/review/structure/review --task ./review-task.txt --directory ./prepared-review --max-prompt-bytes 30000
```

此步骤重新检查当前定义准入与整图身份；历史包可通过核验并不表示今天仍可调用。生成的输入通过[显式 check-input/run-input](leaf-calls.md#调用准备好的叶)使用，不执行图前驱或端口，也不创建 State 或依赖接收方的原定义库。

静态清单记录 `execution_authorized: false`。后续准入检查任务、绑定和所选操作。

### 固定当前预览到持久控制目录

在页面的“Agent 与组合库”中，先预览精确工作流与显式上限，再点击“保存当前预览为完整 manifest”。页面保存当前所选根，不含编辑缓冲与比较目标。成功返回完整包绝对路径、`digest` 与原 `preview_sha256`；正式任务定义使用此 `path` 与 `digest`。页面的“下载 composition-preview.json”仅作阅读辅助，不能替代完整目录。

CLI 使用同一用例，并要求显式提交已审阅的预览摘要：

```bash
ergora workflow preview kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json
# 填入上一步实际返回的 preview_sha256；切勿使用示例占位符创建任务。
ergora workflow plumbing freeze-manifest kernel-delivery 1.0.0 --grant examples/composition/preview-grant.json --preview-sha256 PREVIEW_SHA256
ergora workflow plumbing show-manifest PREVIEW_SHA256 --material
```

完整包保存于当前控制目录的 `composition-manifests/PREVIEW_SHA256/`，沿用 `--home`/`ERGORA_HOME` 与平台默认持久目录，控制目录完整备份会将其一并包含。首次保存重新执行原准入并核验预览摘要；上限或定义身份变动须重新审阅。以相同摘要重试会校验原完整包而不覆盖已有目录；未通过完整核验的文件/定义/材料身份会被显式拒绝。空目录按原合同复制保留但不计入 digest，增删空目录不改变身份。

若保存回复丢失，保留原摘要并调用“按当前摘要读取已保存包”或 `show-manifest`；刷新后可重新预览同一精确版本与上限再读取。读取不要求源库或当前后端可用，可独立使用 `show-manifest` 或 `verify-manifest`，但不得将历史可读等同于当前可执行。HTTP 入口为 `POST /api/composition/manifests`（原 preview 请求附加 `preview_sha256`）与 `GET /api/composition/manifests/PREVIEW_SHA256?material=true`，写入继续要求本地同源与原请求头。保存不创建项目、任务、批准或 Agent 调用。

## 可嵌套工作流定义

基础安装提供 `ergora workflow`，可检查、导入、分享和预览版本化的 Agent 与子工作流 DAG。叶预览列出祖先材料、权限链、命名端口和全局预算。[运行示例](#运行示例)展示操作顺序。正式执行仍遵循原六阶段审批合同。

### 在页面浏览与预览定义

启动 `ergora ui web` 后打开“Agent 与组合库”，无需先登记项目。这些库归属当前持久控制目录，切换项目不会更改它们。

1. 在“内置领域组合”中显式导入所需组合；重复导入同一版本保持同一身份。治理、大型开发与训练提案可分别独立导入。
2. 在 Agent/子工作流列表中选择精确版本。详情展示标准定义、自身完整资源、包文件身份与默认后端请求。包含 Skill 附件的完整包请通过 CLI `export` 分享；页面下载的“定义 JSON”仅含定义正文，不能替代完整包。
3. 选中工作流后检查“静态预览上限 JSON”，再点击“预览完整组合”。初始值取自根定义；修改仅影响本次静态校验，不授予项目权限。错误会直接展示，编辑中的文本保持可继续修改。
4. 在已发布嵌套关系图中选择实例，或用键盘操作实例表按钮，查看完整祖先资源、来源、权限、端口、预算与装配提示。嵌套框、虚线依赖与蓝色具名数据分别表示三种关系，完整路径区分重复引用。“打开所选精确定义”和“打开结构父定义”回到对应编辑器。可下载精确预览 JSON 用于检查与比较。
5. 审阅后点击“保存当前预览为完整 manifest”，将当前根与全部定义/Skill 附件保存到持久控制目录。返回的 `path` 与 `digest` 可作为正式任务定义输入；保存不创建或启动任务。回复丢失时先“按当前摘要读取已保存包”；源库不可用时可用 `ergora workflow plumbing show-manifest PREVIEW_SHA256` 独立核验，详见[固定当前预览到持久控制目录](#固定当前预览到持久控制目录)。

在展开的预览中检查嵌套路径及其继承资源。

修改 instructions/context、完整 Skill 目录与普通附件可使用[CLI 资源修订](../resources.md#修订完整资源文件)：固定原包、预览完整差异与建议摘要、显式接受同一候选，再检查并发布新版本。两类定义共享此合同；二进制文件、可执行位与空目录保持明确，历史文件支持按字节窗口读取。页面的“资源与附件编辑”也支持完整读取/上传、暂存文件操作、预览差异与显式采用摘要，再检查与发布；见[在页面编辑资源与附件](../resources.md#在页面编辑资源与附件)。正文、操作与已接受身份共同进入历史，未应用字节独立保留；下载编辑缓冲不含未编辑原包内容。

修改嵌套组合时，按[依赖链发布步骤](revisions.md#沿完整依赖链发布资源修订)先发布专家与子工作流，再发布新根；从新根重新准备输入，旧快照继续保留旧材料。要确认附件实际送达模型，按[核验附件完整读取](leaf-calls.md#核验附件完整读取)检查本次原生 list/read 证据。

## 导入领域专家组合

使用已保存的清单摘要，将后续叶节点或图的准备工作绑定到本次预览。

修改父子权限时，按[联合修订父子权限](revisions.md#联合修订父子权限)由内层向根逐版本发布，再提供显式 grant 并检查实际调用能力。并行增加同一专家的多个实例须使用不同节点 ID 与完整 all-join；不同审查职责须另发子模板版本，见[重复实例、职责与后端选择](revisions.md#重复实例职责与后端选择)。

### 在页面导入完整工作流目录

在“Agent 与组合库”中点击“导入工作流目录”，填写控制台机器上包含 `workflow.json` 及全部自身资源的目录（下节复盘候选的导出目录同样适用），核对显示的控制目录后显式提交。此库在同一控制目录内共享，不依赖当前项目。回执包含原 ID/版本/digest、定义与资源文件身份；请保留回执，关闭窗口并点击本页的“刷新定义库”，再选择回执中的精确版本。顶部全局“刷新”不重新读取定义列表。

相同内容与版本保持同一身份；同版本不同内容会被拒绝，须改用新版本。导入仅发布该根包，Agent 与子工作流依赖须提前导入；原导入与预览都会检查完整引用、祖先资源与权限。选中新版本后按上文上限预览，再显式保存新 manifest；回退只需重新选择原版本/manifest，旧任务保留原材料。导入不会自动选中新版本、预览、保存或执行。

异常请求可能已经执行。请先刷新定义库并选中原 ID/版本核对 digest，或用 `ergora workflow show WORKFLOW_ID VERSION --material` 读取原包；切勿通过删除原记录强制重试。关闭窗口或离开来源页面后，迟到回复不会操控后续窗口；重新打开须再次核对原记录。HTTP 等价入口为 `POST /api/workflow-definitions/import`，请求体为 `{"directory":"/path/to/workflow-bundle"}`，保留同源保护与 `X-Ergora-Request: 1`。

继续阅读：[工作流数据与执行合同](contracts.md) · [继承资源、权限与静态预算](permissions.md) · [调用与检查冻结的工作流叶](leaf-calls.md)。
