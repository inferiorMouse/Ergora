# 登记项目

[English](../../projects/registration.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

`project add` 创建轻量控制项目，适用于独立 Agent、记忆、Skill 与研究。`project register` 一次性登记业务 Git 根目录、工具绑定、模板、tracker、执行位置与可信检查，并发布正式执行所需的参考项目与策略文件。CLI 与本地 API 共用同一应用用例，不要求 GitHub 或 GitLab 账号。

## 统一登记

安装[控制平面](../install/linux.md)，配置模型认证并选择可信检查。登记已有提交的 Git 仓库，提供仓库之外三个执行目录的绝对路径。登记时校验定义并记录项目修订。

将以下内容保存为 `project.json` 并替换为真实绝对路径。检查采用 argv 数组并在可信检查进程中执行，`{repo}` 展开为任务 checkout 目录。下例仅适用于小型 Python 项目，实际使用请配置项目自身的行为、架构与知识检查：

```json
{
  "schema_version": 1,
  "id": "my-project",
  "repo": "/example/projects/my-project",
  "templates": ["repository-governance"],
  "execution": {
    "installation": "/example/multi-agent-platform",
    "config_directory": "/example/.config/multi-agent-platform",
    "state_directory": "/example/.local/state/multi-agent-platform"
  },
  "tracker": {"kind": "local", "project": "local/my-project"},
  "allowed_paths": ["src", "tests"],
  "checks": {
    "behavior": ["python", "-m", "pytest", "{repo}/tests"],
    "architecture": ["python", "{repo}/checks/architecture.py"],
    "knowledge": ["python", "{repo}/checks/knowledge.py"]
  },
  "scope_policy": {
    "schema_version": 1,
    "protected_paths": [".git", ".symphony", ".agent-control", ".agent-platform-private"],
    "max_changed_files": 200,
    "max_changed_lines": 20000
  }
}
```

```bash
ergora project register project.json --revision 0
ergora project show --effective my-project
ergora project registration my-project
```

新项目使用 revision `0`；升级已有轻量项目时传入 `ergora project show PROJECT --raw --raw` 返回的当前修订。已有项目须保留同一 Git 根目录，未指定的工具绑定保持不变。可选 `bindings` 与 `project bind` 格式相同，缺少正式角色能力或 `stage-json` 协议会被拒绝。可选 `base_sha` 固定已有提交，省略时采用 HEAD。未知字段/版本会被拒绝，项目定义不保存 API 密钥。

使用 `large-change` 时需要提供 `integration`、`compatibility` 和 `migration-rollback`。执行器提供 `scope` 与 `baseline-regression`。同时选择多个模板时，须配置各开发模板要求的检查。

配置目录下会生成：

- `projects/ID.json`：业务仓库、tracker、基线、允许路径与检查。
- `policies/ID/scope.json` 与 `execution.json`：范围策略与启用的开发模板。
- `ergora/registrations/ID.json`：控制目录与定义摘要的归属记录。

控制项目文档是定义与绑定的权威来源，这些生成文件为单向不可变投影，切勿双向手工编辑。`project bind` 仍可修订工具选择。变更基线、模板或可信策略须启用新配置目录以保留已有任务的旧配置，原位置内容冲突不会覆盖。同一配置目录中每个 tracker 仅允许一个业务项目。

## 固定 CPU 文本检查

首次统一登记（`schema_version: 1`）除普通 argv `checks` 外，还可包含非空 `trusted_checks` 映射。此时四份原生投影文件必须均不存在；不支持向已有登记追加声明或从原生文件导入。中断的原登记须用保存的意图恢复。包含此类声明的项目强制走组合正式任务创建路由，原始及直接原生任务创建会在写文件前失败。

每项检查声明 `format: "fixed-text-observations"`、`coverage` 义务、`entrypoint`、精确 `candidate_paths`、包含唯一 `id`/`input`/`expected` 的 `cases` 以及 1–60 秒的 `wall_seconds`。其 `source` 含 `files`（将普通相对路径映射到完整 UTF-8 `text`、原始 `sha256` 与 `executable_bits`）及既有文件清单 `digest`；`runtime` 将 `executable` 固定为所选安装的 `.venv/bin/python`、规范 `resolved` 目标及完整二进制 `sha256`。登记会校验这些身份并冻结完整声明，候选代码不能替换脚本或预期值。

支持范围为使用 Python 标准库的受信任本地 CPU 文本观察。执行器从候选 Git 对象直接读取每个精确选中文件，保留完整 UTF-8/CRLF、blob 身份与文件模式，并以 `-I -B -S ENTRYPOINT INPUT_PATH RESULT_PATH` 调用冻结入口。输入包含原主题、候选材料与用例输入，结果必须仅含 `observations: [{"case_id": "CASE", "value": VALUE}]`。预期值保留在可信比对所有者处。每项检查与每个用例均为强制项；常规候选自定义测试、范围/基线门禁与独立审查照常执行。

结构化输入、预期值与观察值支持 null、布尔、Unicode 字符串、数组、字符串键对象以及 `-(2**53-1)` 至 `2**53-1` 范围内的精确整数。布尔与整数区分；对象键序无关，数组有序，整数 `-0` 等于 `0`。浮点数、小数/指数记法、非有限数与未配对代理项均显式失败。源码与候选文件正文保持原文本，不作此数值解释。

上限为 4 项检查、共 32 个用例、128 KiB 汇总源码/用例值、256 KiB 候选文本及 64 KiB 原始观察。完整编码登记、创建、传输、产物与审查上限同时生效（含执行前的结果预留），转义与重复快照可能导致较小声明也超限，超限直接拒绝完整输入。运行时固定仅覆盖 Python 二进制文件，不覆盖整个标准库或共享库环境。网络隔离、CPU 秒数、内存/磁盘硬限制、第三方包、任意代码执行测试及训练/GPU 质量均不受支持。操作员登记权限为信任前提，不认证受保护人类身份。

## 设计策略登记的当前限制

上例使用统一 `schema_version: 1`。在真正的首次统一登记中附带可选 `design_policy`（与 `trusted_checks` 互斥），可保存完整 `design_policy` 及其 profile/policy 摘要，`project registration` 返回生效的最低问题/知识要求及 `execution_supported: false`；配置 owner 不构成人类身份认证。已有统一登记不能追加 `design_policy`，含 `design_policy` 的登记也不能重新登记、替换或移除策略，已有原生投影不算首次登记。完整输入格式见[项目登记 schema](../../../src/ergora/data/schemas/project-registration.json)。

含 `design_policy` 的项目不能创建或执行旧任务输入：普通/预算任务创建与受管原生执行准入均以 `design_policy_execution_unsupported` / `human_channel_unavailable` 拒绝。这并非可执行设计批准流程；来源日志、可信所有者决策与后续门禁在[当前计划](../PLAN.md)中分阶段交付。切勿通过删除登记、移除 `design_policy` 或切换控制目录绕过拒绝。不含 `design_policy` 的登记保留原有任务与恢复合同。

## 发布中断与恢复

跨 SQLite 与多文件发布会依次记录意图、保存 pending 项目、发布文件并确认 published。登记状态与文件一致性分别报告；已发布但 `consistent: false` 仍须排查漂移。

```bash
ergora project show my-project --raw
ergora project registration my-project
ergora project resume-registration my-project --revision CURRENT_REVISION
```

恢复仅使用已保存的原意图：相同文件可幂等重试，冲突文件原样保留并报错。`pending` 状态禁止修改绑定或启动新正式任务。恢复记录位于控制目录 `registrations/ID/OPERATION.json`，含变更前后项目与来源，`.result.json` 为发布回执；缺失完成回执时同样可用该命令补齐。切勿删除 pending 记录后另交其他定义。

## 读取已登记配置

使用 `ergora project show PROJECT --raw` 查看登记，使用 `ergora project show --effective PROJECT` 查看有效绑定。[候选检查](../development/run-and-recover.md)使用记录的项目修订和原操作标识。

## 显式导入已有登记

已有参考登记必须显式导入，`register` 不会自动接管。先停止该配置目录的登记写者，保留旧任务及原运行目录。导入仅读取同名 `projects/ID.json`、`policies/ID/scope.json` 与可选 `execution.json`，不导入模型密钥或服务设置。

保存 `import.json`，填写已有登记 ID、预期 Git 根目录、启用模板及三个绝对执行目录：

```json
{
  "schema_version": 1,
  "id": "my-project",
  "repo": "/example/projects/my-project",
  "templates": ["repository-governance"],
  "execution": {
    "installation": "/example/multi-agent-platform",
    "config_directory": "/example/.config/multi-agent-platform",
    "state_directory": "/example/.local/state/multi-agent-platform"
  }
}
```

可选 `bindings` 选择角色与支持工具，省略时保留现有控制项目选择（新项目使用默认值）。基线、tracker、检查、允许路径与范围取自旧文件；Git 根目录不符、未知字段/版本、角色能力或检查不足均会被拒绝。若旧执行策略存在，开发模板成员集必须一致并保留原成员顺序与 JSON 排版；若不存在，则显式生成所选开发模板白名单（可能收窄原本未限定的任务类型）。

```bash
# 默认只读预览；新控制项目用 revision 0，已有轻量项目用当前 revision。
ergora project memory import-reference import.json --revision 0
# 审阅 definition、changes、files 与目标 control_home 后，填入该 preview_sha256。
ergora project memory import-reference import.json --revision 0 --apply --preview-sha256 REVIEWED_SHA256
```

预览 `changes` 采用 JSON Pointer，`files` 列出每项 `adopt`/`create` 动作、源原始字节 SHA 与预期投影语义 SHA。`preview_sha256` 绑定目标控制目录、修订、定义与文件意图。应用时会重读并校验源文件，即便只改空白字符也须重新预览。兼容旧文件保留原始字节，仅补建缺失策略与归属记录；导入不扫描或迁移在途任务。

导入复用同一 pending 意图与 `resume-registration` 路径；恢复记录另保存预览 SHA、各源身份与前后控制项目，仅作为恢复证据而非原目录完整备份。若其他进程在预留后改动了已采用文件，恢复会拒绝，须先核验并还原原文件或保留 pending 记录交维护者处理，切勿覆盖原配置绕过冲突。已被其他控制目录占用的登记不能再次采用。

|方法与路径|输入与输出|
|---|---|
|`POST /api/project-registration-imports/preview`|`{"definition": IMPORT_SPEC, "revision": 0}`，返回只读预览|
|`POST /api/project-registration-imports`|同上输入加 `"preview_sha256": "REVIEWED_SHA256"`，显式采用|

继续阅读：[快速上手](../getting-started.md) · [工作流组合](../definitions/workflows/compose.md)。
