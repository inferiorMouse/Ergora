# 交互式 TUI、控制台快捷键与主题

[English](../../operations/tui-and-themes.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

Ergora 提供全屏终端驾驶舱（`ergora ui terminal`）、单色极简主题（`ergora ui theme`）以及 Obsidian 暗色 Web 控制台（`ergora ui web`）。所有界面资源均在本地离线运行。

## 1. 安装可选 TUI 扩展

如需行编辑补全和快捷键交互，请安装可选扩展 `tui`：

```bash
pip install '.[tui]'
```

随时检查可选依赖的就绪状态：

```bash
ergora doctor --json
```

若未安装 `prompt_toolkit`，`ergora ui terminal` 会平滑降级为标准行输入而不会报错。

## 2. 启动与使用终端驾驶舱

![Ergora 内联 TUI 会话示范](../../assets/demos/tui-inline-session.svg)

启动界面后在底部输入。Enter 提交，Esc+Enter 换行，Page Up 和 Page Down 滚动会话。可以先用 `/status`、`/autopilot`、`/card`、`/session`、`/backend` 或 `/help`。

```bash
ergora ui terminal
```

你也可以在启动时绑定项目、挂载 Autopilot 运行、检查或继续已记录的原生 Agent 会话，或显式开启前台原生轮次：

```bash
ergora ui terminal --project demo-opt --run RUN_ID
ergora ui terminal --project demo-opt -p "/status"
ergora ui terminal --project demo-opt -c
ergora ui terminal --project demo-opt --native-session SESSION_ID --enable-turns
```

常用启动参数：

| 参数 | 用途 |
|---|---|
| `--project PROJECT` | 将终端绑定到指定已注册项目 |
| `-p, --prompt PROMPT` | 启动时执行一条初始斜杠命令（或显式开启后的轮次） |
| `-c, --continue` | 挂载当前项目最近活跃的原生会话 |
| `-r, --resume, --native-session SESSION` | 按显式原生会话 ID 挂载当前项目下的已记录会话 |
| `--supervisor-session ID` | 可选：只读检查或绑定持久化 Autopilot 会话 ID |
| `--run RUN_ID` | 可选：直接挂载指定 Autopilot 运行 ID |
| `--agent-role ROLE` | 可选：发起新原生会话时使用的 Agent 角色 |
| `--enable-turns` | 显式开启普通文本输入触发单轮前台原生 Agent 调用 |
| `--banner` | 在非交互 CI 输出中打印无 ANSI 转义的单次横幅 |
| `--allow-shell` | 允许在无 shell 展开前提下直接执行 `!command` 本地命令 |

### 输入前缀

TUI 输入框支持 3 种显式前缀以及需显式开启的普通提示词：

| 前缀 | 行为 | 示例 |
|---|---|---|
| `/` | 执行显式斜杠命令 | `/status`、`/autopilot`、`/card` |
| `!` | 在传入 `--allow-shell` 时直接执行本地命令（关闭 `stdin` 且限制输出长度） | `!git status -sb` |
| `?` | 显示终端内置快捷键说明 | `?` |

在非 TTY 管道输入模式下，未显式传入 `--enable-turns` 时普通文本绝不会静默触发后端调用。

### 核心斜杠命令

斜杠命令支持唯一前缀。例如，`/stat` 对应 `/status`。按 Enter 执行，按 Tab 补全。`/st` 等有歧义的前缀会显示匹配的命令。

| 命令 | 用途 |
|---|---|
| `/status`、`/doctor` | 查看项目状态、原生会话、绑定运行的围栏投影、建议卡片与可选依赖 |
| `/autopilot` | 使用类型化操作检查与控制绑定运行（`status`、`attach`、`detach`、`advance`、`pause`、`checkpoint`、`decide`、`note`、`stop`、`events`） |
| `/card` | 查看第一阶段只读建议卡片、单次确认提交、本地拒绝或查看本次会话内的对比记录 |
| `/session` | 按项目列出、检查、挂载、启动、解绑原生会话或读取 `continuation_receipt` 回执 |
| `/stop` | 按明确目标独立停止：`/stop turn`、`/stop run [原因]` 或 `/stop detach` |
| `/backend`、`/agents`、`/diff` | 按 `preview_sha256` 预览或应用角色后端/模型、查看最近 Agent 运行记录或检查工作区 Git 状态 |
| `/clear`、`/help`、`/exit` | 清空可见记录、查看命令与内置快捷键或退出（`/quit`） |

### 独立身份绑定与第一阶段建议卡片

原生 Agent 会话（`--native-session` / `/session`）严格按当前项目解析，绝不混入监管者会话查找或静默新建；Autopilot 运行（`--run` / `/autopilot attach`）独立挂载并拒绝跨项目错绑。`/card` 基于 `engine.project_session_next` 渲染只读建议卡片，遇到 STOP、过期状态、缺失参数或审查告警时自动抑制提交，仅在人工显式执行 `/card confirm` 时通过类型化引擎 API 提交。

## 3. 终端内置快捷键

终端驾驶舱直接绑定以下按键（随时输入 `?` 或 `/help` 查看）：

| 按键 | 动作 |
|---|---|
| `Enter` | 空闲时提交命令或提示词（运行中也允许直接提交 `/stop`） |
| `Esc+Enter` | 在输入框内换行 |
| `Tab` | 补全斜杠命令 |
| `Ctrl+C` | 空闲时清空输入框；运行中中断当前前台原生轮次、推进或 `!shell` |
| `Ctrl+D` | 空闲时退出；运行中中断当前前台原生轮次、推进或 `!shell` |
| `PageUp` / `PageDown` | 向上或向下滚动输出视图 |
| `?` | 显示快捷键说明 |

## 4. Obsidian 暗色主题

Ergora 默认采用克制的 **Obsidian 暗色** 单色板（`#0D0F12` 画布、`#13161B` 表面、`#F8FAFC` 纯白高亮），搭配黑白单色 **Convergent Prism** 几何标识。

查看主题色板：

```bash
ergora ui theme show
ergora ui theme banner
```

## 5. Obsidian Web 控制台交互

启动本地 Web 控制台（需要 `web` 扩展，`scripts/install.sh` 默认已安装）：

```bash
ergora ui web
```

也可以使用别名 `ergora ui web --port 8977`。控制台仅监听本机回环地址（`127.0.0.1`），零外部 CDN 依赖，并默认启用 Obsidian 暗色主题。

Web 控制台快捷交互：

- 按 `Ctrl+K` / `Cmd+K` 打开命令面板。
- 按 `Alt+G` 打开 Goal Mode 抽屉，按 `Alt+T` 切换 Obsidian 暗色与亮色主题，按 `Alt+R` 刷新工作空间状态。
- 通过右上角状态按钮查看只读 Goal Mode 状态。

参阅[控制台登录](console.md)与[诊断](../reference/cli.md#诊断与修复)。
