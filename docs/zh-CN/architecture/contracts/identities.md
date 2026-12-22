# 内容身份与摘要契约

[English](../../../architecture/contracts/identities.md) · 简体中文 · [文档索引](../../../README.zh-CN.md)

## 身份摘要算法

| 身份对象 | 当前实现与编码方式 | 为何不能用其他算法替代 |
| --- | --- | --- |
| 评测清单（Evaluation manifest） | `improvement.evaluation.manifest_sha256`：`json.dumps(sort_keys=True, ensure_ascii=False, allow_nan=False)` 后取 UTF-8 / SHA-256，保留默认分隔空格 | 仅将原 `_sha` 赋予语义名称；既有的评测套件摘要与候选证据必须保持完全一致 |
| 规范 JSON | `identity.canonical_sha256` 对按键排序、不转义 Unicode、使用紧凑分隔符的 UTF-8 JSON 计算 SHA-256，并拒绝非有限数值 | 原始编译、请求、配置档、审批与回执均依赖这种编码。评测清单使用不同的分隔符。 |
| Skill 目录 | `storage.assets.digest_tree`：按相对路径排序；逐文件记录内容 SHA 与可执行位；文件清单保持原有序 JSON 编码后再计算 SHA-256 | 脚本可执行位与文件内容共同构成资产身份；仅对 `SKILL.md` 做哈希或归一化不同换行符/字节均不充分 |
| 静态 Agent 定义包 | 共享 `storage.assets.digest_tree` 并复用原有 Skill 目录算法，包含 `agent.json` 与全部普通附件；文件资源单独校验原始字节 SHA-256，Skill 校验完整目录摘要 | 精确 ID/版本指向固定包摘要；JSON 重编码不会合并不同包，且资源可读不等于权限或运行时证据 |
| 静态工作流定义包与预览 | 定义包沿用原有 Skill 目录树算法；预览采用按键排序 UTF-8、不转义 Unicode、紧凑 JSON / SHA-256（不含自身 `preview_sha256` 字段） | 涵盖精确根节点与全部引用、结构路径、图与端口、完整静态材料、来源/装配摘要、权限、显式授权与上限；不包含未来运行时的端口值，也不构成正式运行时清单 |
| Agent 结果 / 提示词 / 文件产物 | 由原始所有者对实际固定字节计算 SHA；结果保持按键排序且保留 Unicode 的 JSON | 各自服务于不同用途的真实内容身份，不做所谓统一的“自动归一化” |
| 离线备份清单 | `operations.backups.verify` 对 `manifest.json` 的原始 UTF-8 字节计算 SHA-256；每条文件清单记录真实字节、大小与权限位 | 清单身份仅绑定本次快照，不会改写所引用的既有 Skill、评测或正式证据摘要 |
| 项目登记与投影 | 规范 JSON 的 SHA-256 绑定项目 ID、仓库与归一化定义。所有权标记记录该摘要和控制目录。 | 核验发布身份时检查原操作 ID、意图摘要及日志中的四份投影。登记状态另行报告当前文件与原投影的差异。 |
| 工单与 PR/MR 响应 | 单次成功 GET 完整原始响应字节的 SHA-256，不重编码响应再算同一摘要。工单观测单独保留 `response.etag` 与原始 `updated_at`；PR/MR `review_request` 观测记录 `review.number` 且丢弃响应头，并由 `review.sources` 依据 `candidate-review-context.json` 校验 | 响应中的空白符或字段顺序变化同样会改变 SHA；观测时间与配置身份彼此独立。内容摘要不能推断任务授权、事件去重或远端审批 |

固定测试向量、编译/请求/配置档两套身份、Skill 可执行位以及合成旧状态均作为回归证据持续保留。测试代码仅将原私有 `_sha` 调用迁移为真实语义名称，不修改任何既有身份测试夹具。
