# 从原始证据撰写报告

[English](../../review/evidence-reports.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

`evidence-report` preset 提供只读报告作者 `ergora-evidence-report-author@1.0.9`、工作流根 `ergora-evidence-report@1.0.10` 及独立叶 `root/author`。它将操作员完整提供的工程、研究或实验材料整理为简洁的 Markdown，仅在明确要求时附上静态自包含 HTML，附带来源、实际覆盖范围与未验证范围。与不调用 LLM、直接读取原审查运行的程序化命令 [`review report`](materials.md) 不同，该叶是一次显式的报告作者调用，不签发正式批准。

## 优化报告

给报告作者挂载[优化报告技能](../../../src/ergora/data/presets/skills/ergora-optimization-report/SKILL.md)，内含[报告模板](../../../src/ergora/data/presets/skills/ergora-optimization-report/references/optimization-report-template.md)。

请提供完整原任务、算法/计算/数据流分析（例如原 `ergora-training-flow-map` 结果）、冗余证据、基线以及每次保留试次的完整配置、实际输出路径、原始测量与质量检查。报告依次涵盖范围/目标、源码流与冗余假设、可比基线/候选表格、诊断、决策与剩余瓶颈，完整保留组合配置、负结果、缺失证据以及实测/估算/未验证区分。不同阶段、硬件或有效工作量分表呈现，MFU 按需选用。该作者既不运行流图前驱，也不执行性能测量。

```bash
ergora workflow autopilot start report.yaml --leaf-skill root/author=ergora-optimization-report
```

在 `report.yaml` 中指定 `workflow: evidence-report`。下方独立命令用于基础报告作者。

## 准备原始材料

撰写报告前先读取原始证据。保留[叶节点回执](../definitions/workflows/leaf-calls.md)中的完整输入、提示词与结果、审查覆盖范围、选定交接材料及原始基准作业回执。仅有节选时应记录缺口。

在 UTF-8 `report-task.md` 中写明受众、问题、报告范围、来源身份/时间以及全文或明确选段。为每项来源提供路径/URL/原 run ID、已核验 SHA256/Git OID 及核验原始字节的责任方；仅提供身份字符串时，作者须将其标注为操作员提供（字符串不能自证匹配）。将缺失附件、失败尝试、少数反对意见、未完成成员与未运行检查一并交予作者。性能与质量主张还须提供真实基线/候选、固定工作负载/配置/环境、原始数据、单位、样本/窗口以及独立正确性/质量覆盖。

任务末尾可附如下要求：

```text
请根据以下材料为维护者撰写一份证据报告。先直接回答问题，为每条主张引用来源 ID，
区分原始记录、推论、建议与未验证范围。保留失败、反对意见与缺失覆盖。
同时返回 Markdown 与完整静态 HTML；缺少测量数据时使用说明图或表格。
仅使用下方实际提供的材料，不得编造未读来源或实测数字。
```

若输出面向公开，请先准备可公开的来源内容与逻辑标识，私密原件保持原有访问边界。该只读叶不会自动读取仓库、抓取网页、执行解析器/profiler 或运行工作流前驱。

## 固定定义并显式调用

复用[完整 manifest 与单叶输入](../definitions/workflows/leaf-calls.md#准备完整的单叶输入)。先完成[项目登记](../projects/registration.md)与实际后端认证；导入定义仅发布到本地定义库，不安装 CLI、不改项目绑定也不授予执行权限。

```bash
ergora workflow install-preset evidence-report
ergora workflow show ergora-evidence-report 1.0.10 --material
```

按新根的精确只读上限保存 `report-grant.json`：

```json
{
  "schema_version": 1,
  "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []},
  "limits": {"depth": 4, "instances": 8, "concurrency": 1, "material_bytes": 262144}
}
```

```bash
ergora workflow prepare-manifest ergora-evidence-report 1.0.10 \
  --grant ./report-grant.json --directory ./report-manifest
ergora workflow prepare-from-manifest ./report-manifest root/author \
  --task ./report-task.md --directory ./report-input --max-prompt-bytes 190000
ergora workflow verify-input ./report-input --material
ergora workflow check-input my-project ./report-input --mode text-only
ergora workflow run-input my-project ./report-input --mode text-only --timeout 300
ergora run graph leaf my-project RUN_ID > ./report-observation.json
```

完整 Skill 自包含，在 `text-only` 模式下直接内联即可，无需 MCP 附件或新工具授权。`max-prompt-bytes` 约束完整 UTF-8 prompt 长度，不承诺模型上下文容量。内置作者默认使用 `antigravity-cli` `gemini-4-neon-xhigh`（`effort: "xhigh"`，Linux 或 WSL2）。`root/author` 使用 `inspector` 角色，最低推理强度为 `xhigh`。覆盖须满足该定义下限；切换后端（含原生 Windows 环境）须传入 `--allow-provider-switch`、目标模型、映射后满足下限的推理强度及 `--backend-reason`。切换到自定义 Codex provider 时可通过 `--codex-config` 提供操作员既有配置，模板不存 provider 凭据。准入检查不调用模型，也不证明安装或认证。独立的 `workflow run-input` 不会自动重试或切换提供方。请保留失败、未知或超时的原运行，并沿原所有者对账。

## 检查原结果并导出阅读视图

核对观察结果中的 `run.status` 以及 `input.available`、`prompt.available` 和 `result.available`；仅凭 CLI 退出码 0 不能认定报告成功。完整原结果位于 `result.document`，外层沿用 `summary` 与 `artifacts.response`，其中 `response` 为编写提示约定的 JSON 字符串：

|字段|作者输出|
|---|---|
|`markdown`|含来源与限制的完整 Markdown 报告|
|`html`|默认为空字符串。仅在明确要求时提供结论、数值、来源与限制一致的完整静态 HTML|
|`sources`|包含 `id`/`reference`/`identity`/`coverage` 字符串字段的对象数组，记录实际读取与身份核验覆盖|
|`limitations`|缺失、未读、未验证或不适用范围的字符串数组|

独立 `workflow run-input` 和自动驾驶在主机记录成功前都执行 `evidence-report-v1`。自动驾驶在回放时再次校验。嵌套报告工作流的作者叶子也受该契约约束。校验失败会记录 `invalid_evidence_report`，并保留提供方的原始结果和遥测数据。

自动驾驶收到格式错误的 JSON 或响应结构不符时，默认每轮对每个只读报告作者或试验审查者重试一次。`budget.max_retries` 可设为非负整数，设为 0 即禁用这类重试。重试沿用原截止时间和剩余运行预算。新尝试会收到失败尝试的 ID 以及字段或解析位置。被拒的响应保留在原始记录中，不能作为验收结果。

内层 JSON 必须恰好包含上述四个字段，不能加代码围栏。非空 HTML 必须包含完整文档结构、字符集、视口和离线内容安全策略，例如 `default-src 'none'; style-src 'unsafe-inline'; img-src data:`。资源只能使用文档内片段或允许的内联位图和字体。脚本、事件处理器、表单、框架、相对路径资源及外部加载均禁止。引用可以使用普通 HTTP、HTTPS 和页内链接。

主机在调用、回执检查和冷回放时重新计算 `evidentiary_status`。可查看原始叶观测的 `run` 和 `result`，或自动驾驶 `acceptance_report.leaf_results` 中对应的行。仅当引用列表非空、每项唯一解析到获授权的冻结原件且提供的身份均匹配时，状态才是 `verified_refs`。可引用授权范围内的 URI、稳定别名、SHA-256 或 `<commit>:path`。对 `README.md#L2-L4` 这类内联选段，摘要对应实际提供的摘录。主机不追踪实时链接或可变 HEAD。

空列表、歧义、身份不符或仅部分可解析时，状态均为 `unverified`。`resolved_sources` 和 `unresolved_sources` 按从零开始的下标和失败原因诊断，不披露输入名称。结构有效的报告仍然可用，不自动重试。解析成功不能证明阅读覆盖、事实准确或执行授权。

主机检查摘要和全部报告字段中明显的凭据。公开或对外报告还必须移除私有本地路径。在任务中写明 `audience: public` 或 `audience: internal`。结构化受众参数优先，未指定时按内部报告处理。

两种调用方式都需要核实事实、双视图一致性及浏览器呈现。保留原始观察记录和机器可读材料，将阅读视图导出到新目录。

```bash
python - ./report-observation.json ./report-views <<'PY'
import json
from pathlib import Path
import sys

observation = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if observation["run"]["status"] != "succeeded" or not all(
        observation[name]["available"] for name in ("input", "prompt", "result")):
    raise SystemExit("原报告运行或材料不完整，请保留并核查")
response = observation["result"]["document"]["artifacts"]["response"]
report = json.loads(response)
destination = Path(sys.argv[2])
destination.mkdir()
(destination / "report.json").write_bytes(response.encode("utf-8"))
(destination / "report.md").write_bytes(report["markdown"].encode("utf-8"))
if report["html"]:
    (destination / "report.html").write_bytes(report["html"].encode("utf-8"))
PY
```

导出仅解码原模型字符串，既不覆盖原件，也不手工改写 HTML 冒充 Agent 输出。打开 HTML 前须检查来源与摘录均已转义，不含脚本、事件处理器、远端样式/图片/字体、iframe 或表单；完整自包含页面应包含严格的 meta CSP。Markdown、来源表与 HTML 必须在结论、失败与限制上保持一致，量化图表须引用真实原始数据。若输出不合适，保留首次结果并显式发起新调用另存新版本；导出不是自动批准或重试机制。

HTML 导航、表格、内联 SVG 与原生折叠元素仅为阅读辅助，页面本身不具执行、批准、采用或发布效力。静态检查、模型建议与实际证据验收须分开记录；对外发布、训练、候选采用与人工放行沿用各自既有授权与所有者。

随包[证据报告 Skill](../../../src/ergora/data/presets/skills/ergora-evidence-report/SKILL.md) 定义了作者方法与输出义务。

[候选交接证据](../development/evidence-and-export.md) · [基准作业](../operations/autopilot.md)
