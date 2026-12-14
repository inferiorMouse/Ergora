# 故障排查

[English](../../reference/troubleshooting.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

本页介绍如何诊断和解决 Ergora `0.2.0` 的安装与运行故障。

## 1. 安装与 Web 控制台问题

### 裸装 `pip install .` 后运行 `ergora ui web` 失败

- **现象**：运行 `ergora ui web` 提示缺少 `fastapi` 或 `uvicorn`。
- **原因**：核心 `[project].dependencies` 仅包含 `PyYAML` 与 `jsonschema`。裸跑 `pip install .` 不会安装 `web` 扩展，而 `bash scripts/install.sh` 默认会安装 `web`。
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
- **修复**：显式传入 `--max-prompt-bytes 65536`：

```bash
ergora workflow prepare-from-manifest "$MANIFEST_PATH" root/map \
  --task "$WORK_DIR/task.json" --directory "$WORK_DIR/flow-input" --max-prompt-bytes 65536
```

### `freeze-manifest`、`check-input` 或 `run-input` 报告摘要不匹配

- **现象**：修改 `grant.json` 或 `task.json` 后，Ergora 拒绝旧的 `--preview-sha256` 或 `--input-digest`。
- **原因**：Ergora 将每个状态变更步骤严格绑定到前一步预览或装配产生的精确内容哈希，防止静默漂移。
- **修复**：重新运行 `workflow preview`（更新 `PREVIEW_SHA`）或重新运行 `workflow prepare-from-manifest`（更新 `INPUT_DIGEST`）。

### 默认 Codex 路由失败但显式供应商配置成功

- **现象**：`check-input` 通过，但使用默认 Codex 登录运行 `ergora workflow run-input` 时报路由或认证错误。
- **原因**：`check-input` 仅离线核验静态契约与权限上限，不会请求模型接口。部分环境需要显式指定推理供应商 TOML 配置，而非默认工作区路由。
- **修复**：先用 `ergora run graph leaf demo-opt "$RUN_ID"` 离线检查失败回执（读取命令的退出码为 `0`，字段显示 `run.status: "failed"`、`input.available: true`、`result.available: false`），再用 `--codex-config "$CODEX_CONFIG"` 指向你的私有供应商 TOML 文件重新执行。

## 3. 状态备份与升级问题

### `ergora ops state backup --offline` 因符号链接失败

- **现象**：命令输出 `ERROR: State backup does not follow symbolic links or reparse points: ...`。
- **原因**：按安全设计，`ergora ops state backup` 拒绝跟随 `$ERGORA_HOME` 中的符号链接（例如误放在控制面目录内的 `.venv`），避免备份越界。
- **修复**：将虚拟环境与业务仓库保持在 `$ERGORA_HOME` 之外。停止所有写入进程，移出多余的符号链接目录后，重新执行 `ergora ops state backup "$BACKUP/control" --offline` 与 `ergora ops state verify-backup "$BACKUP/control"`。

### 切换 Ergora 版本后出现数据库结构版本不兼容

- **现象**：Ergora 报错 `Unsupported database schema ...; this Ergora supports consolidated schema 2`。
- **原因**：旧基线数据库与更高版本的数据库都会在不改写原文件和 WAL 旁挂文件的前提下被直接拒收。
- **修复**：切勿用不兼容的程序直接打开原有数据库。请保留或备份现有主目录并为当前版本初始化新的主目录，或按 [状态库迁移](../architecture/state-migrations.md) 与 [备份与恢复](../operations/backup-recovery.md) 同时恢复匹配的应用版本与对应离线备份。

## 4. TUI、快捷键与自定义宠物问题

### `keybindings.json` 损坏导致 `ergora ui keymap` 或 `ergora ui terminal` 报错

- **现象**：抛出指向 `$ERGORA_HOME/keybindings.json` 的显式 `ValueError`。
- **原因**：配置文件存在 JSON 语法错误、未知动作名或为符号链接。
- **修复**：重置为干净的默认快捷键：

```bash
ergora ui keymap --reset
```

### `ergora ui pet install` 拒绝 URL 或图片

- **现象**：远程安装报主机、重定向或图像尺寸错误。
- **原因**：`ergora ui pet install` 仅允许从 `raw.githubusercontent.com` 通过 HTTPS 直连下载精选包、禁止重定向与非公网 IP、仅接受 `.png`/`.webp`/`.gif` 格式，并限制单帧不超过 `4,000,000` 像素（单边 `4096 px`）。
- **修复**：从 23 只精选目录中选择（`ergora ui pet catalog`），或将本地 spritesheet 缩放后用 `ergora ui pet install /path/to/pet-dir --from-dir --slug my-pet` 离线导入。

### 在 `ergora ui terminal` 中输入 `!command` 被拒绝

- **现象**：在 TUI 中输入 `!git status` 提示本地命令执行已禁用。
- **原因**：出于安全考虑，Ergora 默认关闭直接本地命令执行。
- **修复**：使用 `ergora ui terminal --allow-shell` 启动 TUI。开启后命令仍以 `argv` 方式执行、不经过 shell 展开，并强制关闭 `stdin`、限制超时与截断超长输出。

## 5. Windows 与 WSL2 边界

Windows 原生 CLI 支持本地控制台、项目登记和静态组合校验。Linux GPU 租约及任务 MCP 需要 Linux 内核能力。请在 Linux 或 WSL2 的独立虚拟环境和控制目录中运行这些操作。[Windows 安装](../install/windows.md)
