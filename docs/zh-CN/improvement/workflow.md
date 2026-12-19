# 将复盘成果带入下一次任务

[English](../../improvement/workflow.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

用 `ergora exp trajectories --project my-project` 查找已完成的运行，包括值得复现的成功案例。将 `ergora exp telemetry` 和 `ergora exp audit` 与原始回执对照。若要检验更简单的工作流能否保留成果，在明确预算下[观察并回放验证](retrospectives.md#观察已完成的运行并验证工作流提案)。

Ergora 将复盘产出分为三类相互独立的候选：项目记忆、标准 Skill 以及工作流版本。你可以只采用其中任意一类。候选生成、模型审查与导出都不会自动采用任何内容；每份产出都保留各自的原始记录，正式任务仍需重新显式选择并冻结它们。

开始前，请先按[安装与配置](../install/linux.md#选择安装-profile)准备好环境、登记项目并配置实际使用的后端。命令中的 `my-project` 为项目 ID；相对文件路径相对于运行 CLI 的当前目录。网页端填写的路径则指控制台所在机器可读的目录。

```mermaid
flowchart TD
    A["读取同一任务的完整证据与负结果"] --> B["显式选择来源并准备冻结输入"]
    B --> C["运行作者叶与审查叶，保留原始回复"]
    C --> D["检查并导出所选候选"]
    D --> E["Skill：固定可信评价套件，分别评价两侧并显式采用"]
    D --> F["记忆：核对正文、来源与有效期并显式保存"]
    D --> G["工作流：导入新版本，预览权限并保存精确 manifest"]
    E --> H["为新的正式任务显式选择当前材料"]
    F --> H
    G --> H
    H --> I["准备、预览并创建任务，冻结全部祖先材料"]
    I --> J["另行提交六阶段执行并批准精确计划"]
```

## 准备并检查候选

首先[采集并读取完整离线证据](retrospectives.md#完整选择离线证据用于复盘)，保留原任务、运行、回执、文件摘要、失败记录和未知成本。作者与审查者可以使用不同后端；带依赖边的静态图仍需按照模板的[单叶调用步骤](retrospectives.md#生成来源绑定的-skill-复盘候选)完成完整的前驱交接。图定义本身不代表这些叶节点已经执行。

在控制台的“复盘改进”中选择项目与候选方向，准备完整输入，显式调用所选叶节点，然后检查原始结果并导出。CLI 使用 `ergora workflow plumbing retrospective prepare` / `prepare-memory` / `prepare-workflow`，以及对应方向的检查与导出命令。下表链接了完整字段与示例。每次操作后请保存返回的输入摘要、原始结果 SHA256、候选摘要和导出目录；这些信息仅标识本次选择，不代表质量认证。

| 候选类型 | 操作指南 | 显式采用的原接口 |
|---|---|---|
| Skill | [完整 Skill 候选](retrospectives.md#生成来源绑定的-skill-复盘候选) | 导入目录；固定同一可信套件；分别评价两侧并比较；`ergora project skill adopt` |
| 项目记忆 | [记忆候选](retrospectives.md#生成来源绑定的记忆复盘候选) | 使用完整 `memory.txt`、原始来源与原始修订号执行 `ergora project memory save` |
| 工作流 | [完整根工作流候选](retrospectives.md#生成来源绑定的工作流复盘候选) | 使用 `ergora workflow import` 导入新版本；预览原始权限；显式 freeze-manifest |

## 分别采用各类产出

**Skill：** 导入后续版本只会新增一个候选，活动版本（head）保持不变。维护者需提前登记可信套件，固定评价器文件以及 `train` / `validation` / `holdout` 用例；生成器无法更改评价器，也无法访问隐藏的保留集用例。分别评价原基线与候选，审阅完整比较结果，再附带理由执行采用。在控制台中通过“Skill 演进”操作。核心 CLI 步骤如下；请使用每条命令实际返回的摘要与运行 ID。

```bash
ergora project skill import my-project ./candidates/my-skill
ergora workflow plumbing evaluation register my-project ./trusted-suite.json
ergora workflow plumbing evaluation run my-project BASELINE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation run my-project CANDIDATE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation compare my-project BASELINE_RUN CANDIDATE_RUN
ergora project skill adopt my-project --baseline-run BASELINE_RUN --candidate-run CANDIDATE_RUN --revision CURRENT_HEAD_REVISION --reason '已审阅完整评价与适用范围'
```

**项目记忆：** 在“长期记忆”中显式新增或修订条目，选择导出的 UTF-8 文件，并在保存前核对 `receipt.json` 中的来源、ID、预期修订号和有效期。导出回执中的 `save.memory_id` / `save.expected_revision` 分别对应 CLI 的 `--id` / `--revision` 和 HTTP 的 `id` / `revision`；回执本身不是可直接原样提交的 HTTP 请求。新建条目时省略原 ID；修订操作会在原修订历史后追加新修订，不覆盖历史。修订时省略有效期会保留原截止时间；恢复已过期材料不会自动为其续期。

**工作流：** 在“Agent 与组合库”中显式导入完整目录，关闭回执弹窗，点击“刷新定义库”，选中回执中的精确 ID / 版本，然后预览并保存完整 manifest。导入会校验依赖并拒绝缺失的子定义；分享单个根工作流目录时，须一并提供并导入其精确依赖。导入新版本不会改动旧 manifest，也不会自动选中或运行它。

## 冻结下一次输入

准备新工作流时选择已采纳的资源版本。按项目授权生成预览，冻结该预览并验证所得清单。恢复已有运行时使用原清单及回执。[组合指南](../definitions/workflows/compose.md)
