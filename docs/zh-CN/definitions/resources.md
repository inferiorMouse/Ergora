# 修订与读取完整定义资源

[English](../../definitions/resources.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

请先从[专长 Agent 定义](agents.md)获取精确的原 ID、版本和摘要。工作流调用方复用同一完整资源合同，并按[工作流修订指南](workflows/revisions.md)中的依赖发布顺序发布。

## 修订完整资源文件

CLI 可在固定原包的基础上写入完整文件、显式删除文件或新增空目录。先准备新的标准正文与操作目录；未编辑的文件保持原始字节。以下示例在 [`architecture-reviewer 1.0.0` 定义示例](agents.md#创建与修改定义)的基础上添加一个上下文资源。

下列输出文件必须使用 UTF-8 编码。在 Windows PowerShell 5.1 中将 `> 文件.json` 替换为 `| Set-Content -Encoding UTF8 文件.json`；输入编码说明见[Windows 安装指南](../install/windows.md#安装与认证-agent)。

```bash
ergora workflow agents show architecture-reviewer 1.0.0 > base-agent.json
```

运行以下 Python 保存原包摘要，并生成 `resource-changes/changes.json`、完整内容文件和新正文。若版本已存在，请改用未发布的新版本。资源路径相对整个定义包；新增资源声明先填写合法占位摘要，预览将返回实际摘要：

```python
import json
from pathlib import Path

base = json.loads(Path("base-agent.json").read_text(encoding="utf-8-sig"))
definition = base["definition"]
definition["version"] = "1.0.1"
definition["resources"].append({"id": "project-context", "kind": "context",
    "path": "context/project.md", "sha256": "0" * 64})
root = Path("resource-changes")
(root / "files/context").mkdir(parents=True, exist_ok=True)
(root / "files/context/project.md").write_text("Project context: keep complete evidence.\n", encoding="utf-8")
(root / "changes.json").write_text(json.dumps({"schema_version": 1, "operations": [
    {"op": "write", "path": "context/project.md"},
    {"op": "mkdir", "path": "references/empty"}]}), encoding="utf-8")
Path("new-agent.json").write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")
print(base["digest"])  # 替换下面的 BASE_DIGEST
```

```bash
ergora workflow agents revise architecture-reviewer 1.0.0 --base-digest BASE_DIGEST --document ./new-agent.json --resources ./resource-changes --preview-resources > resource-preview.json
```

预览执行完整准入校验但不发布。检查响应中的 `changes`、`directory_changes`、建议 `definition` 与 `candidate`，并将建议正文写入 `new-agent.json`：

```python
import json
from pathlib import Path

preview = json.loads(Path("resource-preview.json").read_text(encoding="utf-8-sig"))
Path("new-agent.json").write_text(json.dumps(preview["definition"], ensure_ascii=False), encoding="utf-8")
```

确认变更后，使用保存的预览显式接受候选，再执行检查与发布：

```bash
ergora workflow agents revise architecture-reviewer 1.0.0 --base-digest BASE_DIGEST --document ./new-agent.json --resources ./resource-changes --accept-candidate ./resource-preview.json --check
ergora workflow agents revise architecture-reviewer 1.0.0 --base-digest BASE_DIGEST --document ./new-agent.json --resources ./resource-changes --accept-candidate ./resource-preview.json
```

`candidate` 同时包含完整包 `digest` 和完整排序后的 `directories`。正文、普通附件、可执行位或目录发生任何变化都必须重新预览并接受；最终检查不会自动刷新资源摘要。预览既不预留版本也不授予项目批准。相同候选可显式重试；若同摘要已有对象的目录集合不同，资源发布会显式拒绝，须递增版本重新预览，不会为旧对象补写缺失目录。资源声明与权限分开管理，添加 Skill 不会授予工具或网络权限。

操作目录中的 `write` 字节来自 `files/<path>`，不使用源文件的可执行位，且清单中不得同时填写 `content_base64`。省略 `executable_bits` 时，已有文件保留原可执行位，新文件默认设为 0；需要时可指定 `0o111` 的子集整数，无法实现的平台会拒绝该操作。普通附件可以是二进制或空文件；声明为 `instructions`/`context` 的文件仍须为非空 UTF-8，Skill 仍须具备完整目录树与合法 frontmatter。

`{"op":"delete","path":"old.bin"}` 仅删除已存在的普通文件；若资源声明仍引用它，须在新正文中显式移除该声明。未列在清单中的文件保持不变。`mkdir` 和 `write` 自动创建缺失父目录；`mkdir` 可保留已有目录。重复操作、大小写冲突以及祖先/后代重叠操作会被拒绝（例如同时 mkdir `new` 与 write `new/a.md`，仅 write 即可创建父目录）。标准 `agent.json` 和 `workflow.json` 只能通过正文入口修改。不支持递归删除、重命名或隐式目录替换。

HTTP 等价入口为 `POST .../revisions/preview-resources`，请求体包含 `base_digest`、完整 `definition` 和 `resource_changes:{"schema_version":1,"operations":[...]}`；其中 write 条目改为携带完整 `content_base64` 而非本地目录。将预览返回的建议正文和 `candidate` 分别作为最终请求体的 `definition` 与 `accepted_candidate`，连同同一 `resource_changes` 提交至原 `/revisions/check` 与 `/revisions`。本地同源规则和 `X-Ergora-Request: 1` 依然适用。HTTP 总请求上限为 `4_000_000` 字节（含 base64）；更大修改请用 CLI。CLI 操作目录（含清单）上限为 10 MB / 500 文件 / 500 目录；最终定义包仍须满足原 10 MB / 500 文件 / 500 目录 / 32 层上限，且写入总字节不超过 10 MB、最多 1,500 项操作。此流程不需要模型认证或后台任务服务。

## 读取固定版本文件

```bash
ergora workflow agents file architecture-reviewer 1.0.0 instructions.md --base-digest BASE_DIGEST --offset 0 --limit 65536
```

文件路径取自该版本 `show` 响应的 `files`；历史读取不要求后端当前仍可调用。响应包含整文件 SHA、可执行位、大小、字节偏移、`content_base64`、`next_offset` 和 `complete`。按 `next_offset` 连续读取直至 null；仅当响应从偏移 0 起包含全部字节时 `complete:true`，后续窗口的最后一页不能单独替代完整文件。偏移按字节计算，UTF-8 字符可能跨页边界，须先合并全部字节再做严格解码。每页 1–65,536 字节，空文件同样支持完整读取；未声明的普通附件也可读取，包外或清单中不存在的路径会被拒绝。

HTTP 入口为 `POST /api/agent-definitions/{id}/{version}/files/read`，请求体为 `{"base_digest":"...","path":"instructions.md","offset":0,"limit":65536}`。该入口仅只读，不执行附件或创建资源会话。分享完整包请使用 `export`。

## 在页面编辑资源与附件

在同一精确版本的“资源与附件编辑”区域操作；所有修改仍相对页面展示的原包，不会改写原包。

1. 在字段中递增并应用版本。如需声明新资源，在 JSON/YAML 的 `resources` 中添加 `id`/`kind`/`path` 及合法的 64 位占位摘要（instructions/context 用 `sha256`，Skill 用 `digest`），先应用正文。普通附件无需声明；删除仍被声明的文件时，同时显式移除或更新其声明。
2. 展开“原包文件：完整读取与下载”，可将完整文本读入草稿或下载原始字节。读取采用连续有界窗口，合并并校验整文件 SHA 后才允许编辑，同时保留 UTF-8 BOM；非法 UTF-8 保持为二进制。标准 JSON 仍仅通过正文入口编辑。
3. 输入包内相对路径，选择完整写入、显式文件删除或新增空目录。可输入完整文本或上传单个完整文件；上传保留原始字节，确认是合法 UTF-8 时可显式转换为文本。可执行位留空则保留原值、新文件默认为 0；需要时可输入每位仅含 0 或 1 的八进制值（如 `100`），不会从上传文件推断可执行位。
4. 点击“暂存文件操作”。列表表示相对原包的完整工作集，后续追加保留此前已采用操作；暂存同一精确路径会显式替换该条目，移除条目则恢复原包行为。修改过的文件应从操作列表点击“编辑操作”，原包文件列表始终读取旧基准。新增 Skill 须逐文件添加完整目录树；省略文件不代表删除；write/mkdir 自动创建父目录，请勿额外添加重叠父目录操作。
5. 完成文件草稿后点击“预览资源候选”，检查文件/目录差异和建议正文，再点击“采用资源摘要”。预览不应用也不发布；采用会将正文、完整操作与已接受身份共同记入一条历史，并在需要重新生成自定义 JSON/YAML 排版前请求确认。随后点击“检查定义候选”，检查通过后再显式点击“发布新定义版本”。

未应用的字段、原文、文件草稿或操作会阻止对旧快照执行检查与发布；任何正文或资源改动都会使上次检查、预览与接受失效，再次编辑须重新预览并采用。撤销/重做会共同恢复已应用正文、完整操作与已接受身份，但仍需重新检查；未应用内容不进入已应用历史。

页面刷新可恢复已应用与未应用缓冲，并重新核验两种已应用正文表示与完整字节；预览与检查结果不复用。不含资源的旧缓冲可正常恢复；损坏缓冲保留原样下载并拒绝发布。浏览器配额耗尽时会显式提示。“下载定义编辑缓冲”包含全部已应用/未应用正文及操作字节，但不包含未编辑的原包文件，因此不是独立的完整定义包。关闭标签页或换机前请发布或保存下载；完整包另通过 CLI `export` 获取。

一个完整操作集最多允许 1,500 项操作和 10,000,000 解码后写入字节（替换同路径时扣除旧条目字节）。超限会在读取/编码并保留新字节前拒绝，保持原集合与草稿不变。HTTP 总请求上限为 4,000,000 字节（含 base64）；更大修改请保留缓冲并改用 CLI `--resources`，控制台不会自动分片或重发请求。页面读取与上传不会启动 Agent 或授予工具权限。

## 资源与存储边界

资源路径必须是使用 `/` 的可移植包内相对路径；拒绝绝对路径、`..`、反斜杠、Windows 保留名称/数据流及大小写冲突。定义包不得包含 `.git`、符号链接、reparse point 或特殊文件，上限为 10 MB、500 文件、500 目录和 32 层目录深度。缺失资源摘要、内容不匹配或无效 Skill frontmatter 均在导入前失败。

当前 schema 拒绝不受支持的 MCP、权限与预算字段；后端绑定中已有的 sandbox 字段继续沿用原工具合同。静态导入既不证明 sandbox 可运行，也不构成权限批准。切勿将凭据值放入可分享定义包；后端认证继续沿用自身登录或环境变量。

定义库保存在持久 State 下的 `agent-definitions/`：`index.json` 将精确 ID/版本映射到包摘要，`objects/<摘要>/` 保存完整包。目录遵循 `ERGORA_HOME`、`--home` 与平台默认值，见[Linux 安装指南](../install/linux.md)。导入先校验并暂存完整树，再通过现有文件锁串行发布；首个对象与索引作为一个完整库同时可见，增量对象先落盘再原子更新索引。中断的导入可安全重试。已发布库缺失索引或已登记对象缺失/被改时拒绝自动覆盖，不会将损坏内容当作可修复缓存。

现有的[升级与持久数据备份恢复](../install/upgrades.md#升级与持久数据)命令会完整保存整个定义库。备份校验会重新核对索引引用、定义身份和每份资源摘要。恢复仍要求原平台、原 State 路径及已停止所有写入者。备份保留资源身份，但既不认证定义包作者，也不证明材料可信。

继续阅读：[创建与修订专长 Agent 定义](agents.md) · [修订与分享精确工作流版本](workflows/revisions.md)。

[内嵌的 `ergora-dev-implementer` 技能](../../../src/ergora/data/presets/agents/ergora-dev-implementer/skills/ergora-dev-implementer/SKILL.md)同时覆盖开发与重构。它指导实施者追踪真实调用方、评估复用或删除方案，并在实际提交上验证结果，无需额外挂载技能。
