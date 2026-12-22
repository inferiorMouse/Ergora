# 配置与认证 Agent

[English](../../agents/configuration.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 安装与认证 Agent CLI

[首次验证输入](../getting-started.md)可在离线检查后结束。运行内置报告作者时，请在 Linux/WSL2 上安装 [Antigravity CLI](backends.md#antigravity-cli)，确认启动终端的 PATH 包含 `agy`，并完成原生登录。执行其他任务前，先用 `ergora project role-bindings PROJECT_ID` 并结合所选定义确认登录方式。

控制面安装器不安装模型 CLI。默认角色调用 PATH 中的 `codex`；选择 Claude Code 时调用 `claude`。在 Linux 上可先保存官方安装器，再执行：

```bash
mkdir -p "$HOME/.local/share/ergora-tools/installers"
curl -fsSL https://chatgpt.com/codex/install.sh \
  -o "$HOME/.local/share/ergora-tools/installers/codex.sh"
sh "$HOME/.local/share/ergora-tools/installers/codex.sh"
export PATH="$HOME/.local/bin:$PATH"
codex --version
codex
```

在 `codex` 首次交互会话中选择账号或 API 认证，详见 [OpenAI 官方安装说明](https://learn.chatgpt.com/docs/codex/cli) 与 [认证说明](https://learn.chatgpt.com/docs/auth)。独立角色调用使用 Codex 自身配置；正式参考模型配置通过下方的[配置正式参考执行](#配置正式参考执行)完成。当仅提供 `--model MODEL` 时，参考模型配置器使用 Codex 原生认证；自定义 API provider 可指定 `--base-url` 及可选的 `--env-key` 环境变量名引用。缺少固定的 API-key 变量不会阻塞能够自行认证的后端，但 provider 自身要求仍然生效，实际认证失败仍为任务失败。请以预期的 `HOME`/`CODEX_HOME` 启动服务；Ergora 不会代为登录或复制账号状态。

Claude Code 为可选工具，按[官方安装说明](https://code.claude.com/docs/en/setup)安装：

```bash
mkdir -p "$HOME/.local/share/ergora-tools/installers"
curl -fsSL https://claude.ai/install.sh \
  -o "$HOME/.local/share/ergora-tools/installers/claude-code.sh"
bash "$HOME/.local/share/ergora-tools/installers/claude-code.sh"
export PATH="$HOME/.local/bin:$PATH"
claude --version
claude
```

在首次交互会话中完成 [Claude 认证](https://code.claude.com/docs/en/authentication)。上述独立安装器不要求 Node.js；若改用 npm 或其他安装方式，请遵循其官方依赖要求。确认命令在启动 Ergora 的同一 shell 中可用后，再执行 `ergora doctor --project PROJECT` 并运行一个明确的小任务。安装/版本检查不证明认证成功或模型任务验收。

## 配置正式参考执行

若外部六阶段安装已初始化原生配置，请从登记路径运行其模型配置器。将 `/PATH/TO/CURRENT_NATIVE` 替换为该路径，并选择受支持的模型。独立 Agent 调用使用后端自身的配置。

```bash
python3 "/PATH/TO/CURRENT_NATIVE/bootstrap/configure-model.py" \
  --model YOUR_SUPPORTED_MODEL_ID
```

若显式选择自定义 Responses API provider，提供其真实 URL 和可选凭据变量名引用：

```bash
python3 "/PATH/TO/CURRENT_NATIVE/bootstrap/configure-model.py" \
  --model YOUR_SUPPORTED_MODEL_ID \
  --base-url https://YOUR_PROVIDER/v1 \
  --env-key YOUR_PROVIDER_KEY
```

`--env-key` 为可选项，接收环境变量名而非密钥本身。配置器会报告 `authentication: not_checked`；写入配置不证明已登录、已连通或模型任务可执行。启动运行时的进程须使用预期的 `HOME`/`CODEX_HOME`，provider 要求与实际认证失败保持可见。请在启动所选服务之前完成配置，或在变更后显式重启相关已停止/受管服务；配置器不会自动重启服务。

## 首个项目与工具选择

页面右上角“新建项目”用于登记已有 Git 仓库，不要求 GitHub/GitLab。在工具绑定页分别选择各层实现：

|层|可选实现|实际消费者|
|---|---|---|
|盘点 / 规划 / 实现 / 审查及训练提案角色|Codex、Claude Code、Antigravity CLI、[pi](backends.md#通过-pi-调用-gemini) 和自定义命令。运行 `ergora project role-bindings PROJECT_ID`，可在 `compatible_tools` 中查看各角色的可选后端。|独立调用与可选六阶段桥接|
|记忆|SQLite|保存、修订、检索与恢复|
|Skill 候选|手动导入|可信评价与显式采用|
|资料来源|明确 URL|有界观察、快照与审阅|
|项目工单|本地手动、GitHub、GitLab|本地手动跟踪；同仓 PR/MR 审查材料采集（GitHub/GitLab 均支持 `ergora review collect`）；GitHub 有界只读检查（`ergora ops github`）|

认证沿用各工具自身的登录或环境变量。配置只保存凭据变量名，不在网页填写密钥。各角色分别选择模型。pi 需要指定 `provider/model`。实现与审查默认均使用 Codex。自定义命令通过 stdin 接收 prompt，以 argv 启动，不经 shell 拼接。已安装、已连通、已认证与通过任务验收是彼此独立的状态。

## 有效绑定与运行快照

`ergora project show --effective PROJECT_ID` 与 `GET /api/projects/PROJECT_ID/configuration` 返回同一份只读结果，`ergora project show PROJECT_ID` 同时返回 `raw` 和 `effective`。只需已保存的文档时加 `--raw`。两个视图都会隐藏代理凭证。轻量项目的有效视图使用 `schema_version: 1`、`resolution_version: 1` 和 `scope: project-bindings`。统一注册项目使用 `scope: registered-project`，并在 `registration` 中包含规范化定义、摘要与发布状态，涵盖模板、执行目录及检查/策略。模板输入、工具内部默认值、认证和服务连接仍由各自入口负责。统一注册、发布一致性检查和恢复原始发布意图见[项目登记](../projects/registration.md)。

`project` 包含 ID、Git 根目录和当前 revision；`layers` 中每项含 `binding`、`source` 与 `validation`。来源 `project` 标识已保存字段；`inherited` 表示项目缺少角色时继承 `bindings.implementer`；`default` 表示缺少支持层时采用固定默认值：memory=sqlite、research=urls，其余支持层=manual。新建项目仍保存创建当时生效的完整推荐绑定。

`sha256` 在移除自身字段后计算，采用排序键、紧凑分隔符、保留 Unicode 且拒绝非有限数字的 UTF-8 JSON。它仅标识该视图内容，不能替代正式任务、产物或可信检查的证据摘要。视图校验不调用工具；无效继承会报告精确的层错误，须显式保存兼容绑定。认证与可用性另通过 doctor 检查。

独立 Agent 调用在启动工具前将该视图保存为运行记录的 `configuration`，并保留原 `binding`/`project_revision`。通过主入口创建的正式任务在创建时冻结该视图；旧创建路径在首次接入可选执行器时将其写入 `agent-bindings.json`。后续项目或推荐默认值修改不会更新在途任务。缺少此附加字段的旧任务继续读取原绑定快照，不补造历史来源；旧运行记录也不改写。Skill/记忆实际上下文另行记录在调用记录中。当前快照不宣称冻结所有外部工具的内部行为。

继续阅读：[登记项目](../projects/registration.md) · [选择与调用 Agent 后端](backends.md)。
