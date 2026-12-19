# 对已导出候选运行已登记的固定检查

[English](../../development/run-and-recover.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

使用原项目的登记与控制目录。从原导出意图和回执获取任务 ID、运行 ID、候选提交以及导出意图的 SHA256。检查会重新验证这些值和本地 Git 对象。

冻结完整审查清单并保留其 `digest`。从清单中选择确切的审查实例。其直属工作流必须包含一个只读审查叶节点，并通过 all-join 返回该节点的结果。审查节点必须接收原始任务，并拥有材料包所需的读取权限。参阅[固定检查门控审查](../definitions/workflows/compose.md#用已完成的固定检查门控建议性审查)。

将以下字段保存为 `candidate-check.json`，替换占位符为原值及审查包和 manifest 的绝对目录路径；设置整数额度满足 `1 <= cleanup_seconds < wall_seconds <= 3600`（清理预留包含在总墙钟内）：

```json
{
  "task_id": "SOURCE_TASK_ID",
  "run_id": "SOURCE_RUN_ID",
  "candidate_sha": "CANDIDATE_SHA",
  "export_intent_sha256": "EXPORT_INTENT_SHA256",
  "verification_sha256": "VERIFICATION_SHA256",
  "packet": "/absolute/path/to/review-packet",
  "packet_sha256": "PACKET_SHA256",
  "manifest": "/absolute/path/to/review-manifest",
  "manifest_digest": "MANIFEST_DIGEST",
  "instance": "root/correctness/review",
  "wall_seconds": 300,
  "cleanup_seconds": 20
}
```

审阅精确请求字节、计算该文件哈希，并以一个稳定操作 ID 显式确认：

```bash
REQUEST_SHA256=$(sha256sum ./candidate-check.json | cut -d ' ' -f 1)
ergora workflow plumbing candidate-check authorize PROJECT OPERATION_ID --request ./candidate-check.json \
  --request-sha256 "$REQUEST_SHA256" --revision CURRENT_REVISION --confirm
ergora workflow plumbing candidate-check status PROJECT OPERATION_ID
```

已登记执行器监听器可消费已保存请求；直接执行使用同一执行器锁。单请求模式可将 `JOB_ID` 设为返回的 `job_id`，将 `EXECUTION_STATE` 设为 `ergora project show PROJECT --raw` 中的 `registration.definition.execution.state_directory`，就地使用保存的信封：

```bash
ergora workflow plumbing candidate-check worker PROJECT \
  --request "$EXECUTION_STATE/requests/fixed-candidate-check/${JOB_ID%-*}/$JOB_ID.json"
```

回复丢失后，用同一操作 ID 运行 `ergora workflow plumbing candidate-check status` 读取原作业，传入返回的 SHA256 固定后续读取或请求停止：

```bash
ergora workflow plumbing candidate-check status PROJECT OPERATION_ID --job-sha256 JOB_SHA256
ergora workflow plumbing candidate-check stop PROJECT OPERATION_ID --job-sha256 JOB_SHA256 --confirm
```

停止仅围栏该检查作业，`stop_requested` 记录该围栏。最终检查器启动与成功终态发布共用同一作用域准入门禁。若原时钟在工作前不可用，持久的 `body_started: false` 观察支持直接终结该原拒绝，无需重派检查器或宣称子进程清理。若原检查器终态缺失，即便 `outer_cleanup_confirmed: true`，作业仍可保持 `unknown`。以完全相同授权重复既有操作 ID 仅读取原记录（包括已存许可无可见请求时的 `request_not_observed`），原尝试与时钟仍生效。

已核验终态回执提供 `receipt_sha256`；存在时，`fixed_results_sha256` 标识该候选已登记固定检查的观察与对比报告。该独立作业仅覆盖固定检查；源任务的正式验证、审查与候选发布保留其原有证据与权限。
