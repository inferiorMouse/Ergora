# 内容身份与摘要契约

[English](../../../architecture/contracts/identities.md) · 简体中文 · [文档索引](../../../README.zh-CN.md)

## 身份摘要算法

| 身份对象 | 当前实现与编码方式 | 为何不能用其他算法替代 |
| --- | --- | --- |
| 评测清单（Evaluation manifest） | `improvement.evaluation.manifest_sha256`：`json.dumps(sort_keys=True, ensure_ascii=False, allow_nan=False)` 后取 UTF-8 / SHA-256，保留默认分隔空格 | 仅将原 `_sha` 赋予语义名称；既有的评测套件摘要与候选证据必须保持完全一致 |
| 参考规范 JSON（reference canonical JSON） | 冻结的 `dev_platform.contracts.canonical_sha` / 适配器 sha：按键排序、UTF-8、不转义 Unicode、紧凑分隔符、拒绝 `NaN` | 原始编译、请求、配置档、审批与回执均使用该身份，不能与评测摘要合并 |
| Skill 目录 | `storage.assets.digest_tree`：按相对路径排序；逐文件记录内容 SHA 与可执行位；文件清单保持原有序 JSON 编码后再计算 SHA-256 | 脚本可执行位与文件内容共同构成资产身份；仅对 `SKILL.md` 做哈希或归一化不同换行符/字节均不充分 |
| 静态 Agent 定义包 | 共享 `storage.assets.digest_tree` 并复用原有 Skill 目录算法，包含 `agent.json` 与全部普通附件；文件资源单独校验原始字节 SHA-256，Skill 校验完整目录摘要 | 精确 ID/版本指向固定包摘要；JSON 重编码不会合并不同包，且资源可读不等于权限或运行时证据 |
| 静态工作流定义包与预览 | 定义包沿用原有 Skill 目录树算法；预览采用按键排序 UTF-8、不转义 Unicode、紧凑 JSON / SHA-256（不含自身 `preview_sha256` 字段） | 涵盖精确根节点与全部引用、结构路径、图与端口、完整静态材料、来源/装配摘要、权限、显式授权与上限；不包含未来运行时的端口值，也不构成正式运行时清单 |
| Agent 结果 / 提示词 / 文件产物 | 由原始所有者对实际固定字节计算 SHA；结果保持按键排序且保留 Unicode 的 JSON | 各自服务于不同用途的真实内容身份，不做所谓统一的“自动归一化” |
| 离线备份清单 | `operations.backups.verify` 对 `manifest.json` 的原始 UTF-8 字节计算 SHA-256；每条文件清单记录真实字节、大小与权限位 | 清单身份仅绑定本次快照，不会改写所引用的既有 Skill、评测或正式证据摘要 |
| 项目登记、投影与导入预览 | 按键排序 UTF-8、不转义 Unicode、紧凑分隔符、拒绝 `NaN` 的 JSON / SHA-256；登记摘要绑定 `id`/仓库/归一化定义，预览额外绑定 `control_home`/修订号/绑定/差异/源 SHA 与投影摘要 | 仅项目顶层拥有绑定；旧文件 SHA 单独对原始字节计算，因此空白符变化同样会使导入预览失效，不会通过重编码旧文件伪造一致性 |
| 工单响应 | 单次成功 GET 完整原始响应字节的 SHA-256；`ETag` 与原始 `updated_at` 单独保留，不重编码响应再算同一摘要 | 响应中的空白符或字段顺序变化同样会改变 SHA；观测时间与配置身份彼此独立。内容摘要不能推断任务授权、事件去重或原子写版本 |
| 候选评论身份 | 复用 `storage.assets.canonical_sha256` 的排序 UTF-8、不转义 Unicode、紧凑 JSON / SHA-256；固定正文中的不透明名称额外做 JSON 字面量及 Markdown/提及字符转义 | 意图（intent）、逻辑范围、尝试（attempt）与观测各自拥有不同摘要；原生 POST/GET 响应另行保留原始字节摘要。标记文本、当前匹配或重编码投影都不能证明原始请求的因果关系 |
| 候选标签身份 | 类型 `candidate-label-add` 使用统一 SQLite schema 2 回写表；冻结完整 ID 请求、单个标签以及服务端返回的 issue/repo/label 节点 ID，不改写原评论格式 | 每个候选仅有一个标签语义槽位；改名或新建请求 ID 无法绕过。仅当原始 200 响应无 GraphQL 错误、回显值一致且目标在原始响应的有界分页内匹配时才保存 ack。`clientMutationId` 不是幂等键；当前查询分页不能替代原始回执；暂不支持 GitLab 标签 |
| 远端候选观测 | 原始来源/创建/运行/导出身份来自任务共享投影；原始导出所有者读取当前本地 ref 以及原始基线/候选提交，各平台完整 200 响应摘要彼此独立 | 不持久化保存也不重编码旧意图；三类 ref 比较各自独立，404 视为不确定态。当前仓库原生 ID 既不是创建时的原始身份，也不是共享快照或 CAS，更不能证明原始尝试、历史唯一性或推送作者 |
| 已有审查链接 | `candidate-review-context.json` 拥有已保存文档及其 `review_request` 子契约；统一 SQLite schema 2 包含 `candidate_review_links`，逻辑范围与完整文档各有独立规范 SHA | 绑定原始来源/创建/运行/候选/导出；当前原生编号/`iid`、全局 ID 与节点 ID 单独保存。按候选唯一，不可变重试直接返回历史记录。完整正文中的 null/空值原样保留，保存、离线加载与备份校验规则完全一致。仅属本地上下文，不是远端尝试、快照/CAS 或审批 |

固定测试向量、编译/请求/配置档两套身份、Skill 可执行位以及合成旧状态均作为回归证据持续保留。测试代码仅将原私有 `_sha` 调用迁移为真实语义名称，不修改任何既有身份测试夹具。
