# 故障排查

[English](../../reference/troubleshooting.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

本页介绍如何诊断和解决 Ergora `0.2.0` 的安装与运行故障。

## 1. 安装与 Web 控制台问题

### 裸装 `pip install .` 后运行 `ergora ui web` 失败

- **现象**：运行 `ergora ui web` 提示缺少 `fastapi` 或 `uvicorn`。
- **原因**：裸跑 `pip install .` 不会安装 `web` 扩展，而 `bash scripts/install.sh` 默认会安装 `web`。
- **修复**：在同一虚拟环境中补装 `web` 扩展：

```bash
.venv/bin/pip install '.[web]'
```

### `scripts/install.sh` 拒绝覆盖 `~/.local/bin/ergora`

- **现象**：安装脚本提示 `Existing ~/.local/bin/ergora belongs to another installation. Choose ERGORA_BIN_DIR.`。
- **原因**：`~/.local/bin/ergora` 当前指向其他虚拟环境或历史发布目录。
- **修复**：指定其他可执行目录（`ERGORA_BIN_DIR="$HOME/bin" bash scripts/install.sh`），或在核对无误后移除旧软链再重新运行 `scripts/install.sh`。

### 回环地址 HTTP POST 返回 403 或 Origin 拒绝

- **现象**：直接用 `curl` 向 `http://127.0.0.1:8977/api/...` 发送 POST 请求失败。
- **原因**：本地控制台对写操作接口强制校验本机回环 `Origin` 与 `X-Ergora-Request: 1` 请求头。
- **修复**：通过 Web 界面或 `ergora` CLI（与 HTTP 共享同一套用例）操作，或在本地脚本中显式携带回环 `Origin` 与 `X-Ergora-Request: 1` 请求头。

## 2. 组合与叶节点执行问题

### `prepare-from-manifest` 因提示词字节上限失败

- **现象**：叶节点的完整编译输入超过 `--max-prompt-bytes` 上限，`prepare-from-manifest` 失败。
- **原因**：编译后的输入计入全部祖先及叶节点资源和完整任务正文。

提高上限前先检查任务和资源。以下示例使用教程中的叶节点、65,536 字节预算和新输出目录。

```bash
ergora workflow plumbing prepare-from-manifest "$MANIFEST_PATH" root/author \
  --task "$WORK_DIR/task.json" --directory "$WORK_DIR/flow-input" --max-prompt-bytes 65536
```

### `freeze-manifest`、`check-input` 或 `run-input` 报告摘要不匹配

授权变更后重新预览并冻结。任务变更后重新装配输入。修改包外文件不会改变已有冻结副本。重试前先验证包，并比对其自身回执的摘要。校验失败时保留原件。

### 静态准入通过但供应商调用失败

在准入回执中查看所选后端。教程的 `root/author` 默认使用 Antigravity CLI，按对应客户端检查[安装与认证](../agents/configuration.md)。显式 `--codex-config` 适用于 Codex 绑定。`check-input` 无法证明供应商可用。

若本次尝试有运行 ID，再次调用前先查 `ergora workflow plumbing graph leaf demo-opt "$RUN_ID"`。成功读取的记录中也可能出现 `run.status: failed`。检查原始输入、错误和结果是否可用。

## 3. 状态备份与升级问题

### `ergora ops state backup DIRECTORY --offline` 因符号链接失败

- **现象**：命令输出 `ERROR: State backup does not follow symbolic links or reparse points: ...`。
- **原因**：按安全设计，`ergora ops state backup` 拒绝跟随 `$ERGORA_HOME` 中的符号链接（例如误放在控制面目录内的 `.venv`），避免备份越界。
- **修复**：将虚拟环境与业务仓库保持在 `$ERGORA_HOME` 之外。停止所有写入进程，移出多余的符号链接目录后，重新执行 `ergora ops state backup "$BACKUP/control" --offline` 与 `ergora ops state verify-backup "$BACKUP/control"`。

### 切换 Ergora 版本后出现数据库结构版本不兼容

可写打开前先运行 `ergora ops state info`，比较实际的 `database_schema_version` 与软件支持的 `current_schema_version`（3）。通过校验的版本 2 数据库支持只读检查和离线备份。先停止写入并[备份全栈](../operations/backup-recovery.md)。首次正常可写打开时，迁移会先备份，并要求 `kernel_runs` 和 `memory_mirrors` 均为空。

任一表有数据时，用匹配的旧版检查并归档原记录。遇到不支持的版本或需要回滚时，一并恢复匹配的发行版和离线备份。[迁移与回滚](../architecture/state-migrations.md)

## 4. TUI 与快捷键问题

### `keybindings.json` 损坏导致 `ergora ui keymap` 或 `ergora ui terminal` 报错

- **现象**：抛出指向 `$ERGORA_HOME/keybindings.json` 的显式 `ValueError`。
- **原因**：配置文件存在 JSON 语法错误、未知动作名或为符号链接。
- **修复**：重置为干净的默认快捷键：

```bash
ergora ui keymap --reset
```

### 在 `ergora ui terminal` 中输入 `!command` 被拒绝

- **现象**：在 TUI 中输入 `!git status` 提示本地命令执行已禁用。
- **原因**：出于安全考虑，Ergora 默认关闭直接本地命令执行。
- **修复**：使用 `ergora ui terminal --allow-shell` 启动 TUI。开启后命令仍以 `argv` 方式执行、不经过 shell 展开，并强制关闭 `stdin`、限制超时与截断超长输出。

## 5. Windows 与 WSL2 边界

Windows 原生 CLI 支持本地控制台、项目登记和静态组合校验。Linux GPU 租约及任务 MCP 需要 Linux 内核能力。请在 Linux 或 WSL2 的独立虚拟环境和控制目录中运行这些操作。[Windows 安装](../install/windows.md)
