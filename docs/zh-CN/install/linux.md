# 在 Linux 或 WSL2 上安装

[English](../../install/linux.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

Ergora 提供 CLI 和本地控制台。安装控制平面后，再配置项目需要的工具与服务。[Windows 安装](windows.md) · [当前范围](../PLAN.md)

按[入门指南](../getting-started.md)安装预设并冻结选定的工作流。

若已有本地候选，可直接从[审查材料包](../review/materials.md)起步：无需登记项目或登录模型，即可冻结完整 Git 对象、原需求、显式调用方与祖先规则；也可用 `review collect` 通过只读访问绑定明确的 GitHub/GitLab 来源，再离线核验包。自动领域审查与远端发表反馈分别独立实施。

## 在干净环境中安装

基础依赖为 Linux、Git、Python 3.11+ 和 venv / pip。在 Ubuntu 24.04 上可先安装系统基础包：

本指南安装 `v0.2.0` 标签。在已有克隆中，请先选择该标签，再运行安装器。历史发布标签保持其原始打包定义。如需安装某份验收记录或[新手入门](../getting-started.md)对应的构建，请先克隆仓库并执行 `git checkout --detach FULL_COMMIT_SHA`，再运行 `scripts/install.sh`。

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git python3 python3-venv
git clone --branch v0.2.0 https://github.com/inferiorMouse/Ergora.git
cd Ergora
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
ergora ui web
```

在本地登录控制台。网页资源与图组件已随 Python 包分发，无需 Node、运行时 CDN 或前端构建。安装脚本将应用装入 `~/.local/share/ergora-app/venv`，并将命令链接至 `~/.local/bin/ergora`。运行数据默认存放在独立的 `~/.local/share/ergora/` 目录；可通过 `ERGORA_HOME` 或全局 `--home` 选项指定持久目录。容器部署应持久化这些目录及业务仓库。详见[控制台登录](../operations/services.md#登录本地控制台)。

若已有 Python 环境，也可安装至自定义虚拟环境：

```bash
python3 -m venv .venv
.venv/bin/pip install '.[web]'
.venv/bin/ergora ui web
```

### 选择安装 profile

默认 profile 为 `control`。在源码目录中运行 `bash scripts/install.sh --profile development` 或 `--profile research`；Windows 使用 `-Profile`，见[Windows 安装指南](windows.md)。

|Profile|已安装的 SDK|额外准备|
|---|---|---|
|`control`|Web 控制台|所选 Agent CLI 与认证；本地项目可先使用 SQLite 与手动操作|
|`development`|Web 控制台|所选开发工具与凭据|
|`research`|Web 控制台|可信评价器。按选定负载配置 GPU 工具。|

安装后运行 `ergora tools profiles` 查看同源配方（本地 API：`GET /api/installation-profiles`）。该描述仅是安装配方，实际状态需另行通过 `ergora doctor --project PROJECT` 与任务验收核查。安装 profile 不会启动服务、登录模型或运行训练；SDK 已安装不证明服务连通、工具已认证或结果已验证。

### 准备离线依赖

在联网环境中为目标操作系统、Python 版本和架构准备好全部构建与运行 wheel，再在匹配环境中离线安装。以下命令在源码根目录执行，缓存目录可按需调整：

```bash
mkdir -p "$HOME/.local/share/ergora-tools/wheels"
python3 -m pip wheel --wheel-dir "$HOME/.local/share/ergora-tools/wheels" \
  '.[web]' setuptools wheel
PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/.local/share/ergora-tools/wheels" \
  bash scripts/install.sh --profile research
```

安装器继续通过 pip 读取本地源码与缓存。若缺少兼容 wheel 或构建依赖，pip 会显式报错，补齐缓存后重试即可。离线缓存不包含外部 Agent、参考服务二进制、系统包或模型，须按各自指南另行准备。Windows 同样使用 pip 的 `PIP_NO_INDEX`/`PIP_FIND_LINKS` 环境变量及对应的 Windows wheel。
