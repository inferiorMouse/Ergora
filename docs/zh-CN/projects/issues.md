# 只读工单绑定与 GitHub 检查

[English](../../projects/issues.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 配置只读 tracker 绑定

项目可绑定 GitHub 或 GitLab 来源，用于离线/本地工具诊断（`ergora doctor --project PROJECT`）与显式同仓 PR/MR 审查材料采集（`ergora review collect`）。先用 `ergora project add` 登记业务 Git 仓库，再保存包含项目命名空间与 API 地址的 tracker 绑定。下方文件仅保存环境变量名，真实密钥值设置在运行 CLI 的环境中：

```json
{
  "tool": "gitlab",
  "project": "team/subgroup/repository",
  "api_url": "https://gitlab.com/api/v4",
  "token_env": "GITLAB_TOKEN"
}
```

保存为 `tracker.json` 后，按当前项目修订号绑定：

```bash
ergora project show PROJECT --raw
ergora project bind PROJECT tracker --binding tracker.json --revision 1
ergora doctor --project PROJECT --json
```

`--revision` 填写 `ergora project show PROJECT --raw` 返回的当前值。GitHub 绑定使用 `"tool": "github"` 与 `"project": "owner/repository"`，默认 API 为 `https://api.github.com`，REST 版本默认固定为 `2022-11-28`（可用 `api_version` 显式覆盖）。GitLab 默认 API 为 `https://gitlab.com/api/v4` 并支持完整子组路径。自托管 API 必须使用 HTTPS（仅回环地址允许 HTTP）。公开仓库可省略 `token_env` 匿名读取；若已配置变量名但环境中缺少值，请求会显式失败。未知字段与 URL 中的凭据会被拒绝，且不跟随重定向。

## 通过 `ergora ops github` 只读检查 GitHub

`ergora ops github` 提供严格只读、有界的 GitHub 检查能力，不包含任何远端写入或变更路径：

```bash
ergora ops github diagnostics --repo owner/repository
ergora ops github repo --repo owner/repository
ergora ops github issue --repo owner/repository 7
ergora ops github pr --repo owner/repository 11
ergora ops github refs --repo owner/repository feature/branch --base main
```

- 默认仅允许访问 `https://api.github.com`（使用 GitHub Enterprise HTTPS 地址或本地回环夹具时需显式传入 `--allow-custom-api-url`）。
- 当 `GITHUB_TOKEN`（或 `--token-env`）未设置时使用匿名公开读取；绝不会通过明文 `http://` 发送凭据。
- 每次 GET 请求均采用 20 秒 socket I/O 超时、1 MiB 完整响应上限，不跟随重定向且无自动重试。
- 工单与 PR 正文保持纯文本并标记 `context_only: true`，既不授予执行权限，也不触发远端写入。

## 采集 PR/MR 审查材料

结合 GitHub 或 GitLab 绑定文件运行 `ergora review collect`，可将原生 PR/MR 观测与精确本地 Git 对象一同冻结供离线审查。完整采集与离线核验步骤见[审查材料包](../review/materials.md)。

## 项目 tracker 后端边界

`ergora.issues.backends`（`IssueBackend`、`GitHubBackend`、`GitLabBackend`）、`ergora.issues.identity` 与 `ergora.issues.remote_readonly` 负责原生路径、请求头、响应校验与只读字段投影。该层仅执行 GET 读取：Ergora 不会轮询远端工单列表、发送评论、修改标签或审批/合并 PR/MR。

继续阅读：[审查材料包](../review/materials.md) · [工作流组合](../definitions/workflows/compose.md)。
