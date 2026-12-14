# 最底层：存储、标识与安全原语

[English](../../design/storage-and-identity.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计哲学与第一性原理](overview.md)

Ergora 的所有高层承诺——可复现运行、防篡改交接、崩溃安全停机与跨平台一致——全部建立在第 0 层之上：`storage/` 与 `runtime/`。如果底层会泄漏文件描述符、轻信墙钟时间、误跟符号链接或反向导入上层业务逻辑，那么上层再精妙的提示词与编排设计都无法保证系统可靠。

本章拆解第 0 层为什么这样划分、为什么它的接口被刻意收窄，以及哪些真实的操作系统故障模式塑造了这些原语。

## 为什么 `storage/` 与 `runtime/` 必须对其他包零出边

在 `tests/test_repo_governance.py` 中，Ergora 用静态门禁锁死了一条铁律：**`storage/` 与 `runtime/` 均不得导入任何其他 Ergora 包**，且 `runtime/` 连 `storage/` 也不导入。

```mermaid
flowchart BT
  Stdlib["Python 标准库与操作系统原语\n(os, sqlite3, hashlib, fcntl, subprocess, pathlib)"]
  Storage["storage/\n原子文件 · 内容哈希 · 钉扎目录遍历\n严格 URL 校验 · 加固 Git · SQLite 控制状态"]
  Runtime["runtime/\n单调与 boot-ID 时钟 · 进程收割\n本地 GPU 池与 subreaper 守卫 · Landlock 沙箱"]
  Upper["全部上层包\nconfiguration/ · definitions/ · agents/ · autopilot/ · 各领域引擎 · interfaces/"]

  Stdlib --> Storage
  Stdlib --> Runtime
  Storage --> Upper
  Runtime --> Upper
```

为什么要划这条看似严苛的红线？

- **从根部杜绝循环依赖**：所有上层模块都能安全组合原子写入、URL 校验与进程监督原语，而绝不会在底层滋生包级环路。
- **支撑无第三方依赖的原生隔离（`python -P -S`）**：多处安全关键入口（包括原生工作节点门禁与封存的 `GATE_SOURCES` 模块）必须在未安装第三方库时依然可导入。保持 `storage/assets.py`、`storage/urls.py` 与 `runtime/*` 为纯标准库模块，确保底层安全原语绝不因缺少 Web 框架或 Schema 库而失效。
- **独立可测性**：存储耐久性、符号链接拒绝、时钟单调性与 GPU 进程回收都可以脱离 FastAPI、Temporal 与大模型后端直接做高强度压力测试。

## 内容标识与原子耐久性

Ergora 将持久化状态明确拆为两种各司其职的存储形态：

- **SQLite 控制面索引（`storage/state.py`）**：在单一清晰的 `schema_version: 1` 基线下保存可变索引元数据——已登记项目、运行记录、租约表与状态指针，查询高效且具事务性。
- **不可变内容寻址文件（`storage/assets.py`）**：将 Skill 目录树、Agent/Workflow 定义、冻结清单、叶输入包与回执存为按 SHA-256 寻址的规范文件。

为什么不全部塞进 SQLite，或全部存成普通 JSON 文件？把多文件 Skill 树与大证据快照塞进 SQLite 会让控制库迅速膨胀且不利于离线核验；反过来，如果只用扁平目录，并发列表查询与状态更新又极易竞态且低效。将**可变索引（SQLite）**与**不可变载荷（SHA-256 文件）**分离，同时换来了高速检索与离线可核验的密码学原件。

### 原子落盘、二进制读取与消除符号链接竞态

直接调用 `Path.write_text()` 或 `Path.read_bytes()` 会在三类真实工程故障下失守，Ergora 对它们逐一设防：

1. **崩溃撕裂写**：全部权威文件统一经 `write_atomic_bytes(..., mode=0o600)` 写入——先写同目录临时文件、对文件描述符执行 `fsync`、原子 `os.replace`，再执行 `fsync_directory`，保证断电或进程被杀后不会残留半截 JSON。
2. **Windows 文本模式损坏**：底层 `os.open` 统一附带 `getattr(os, "O_BINARY", 0)`，防止原生 Windows 自动转换 CRLF 或在 `0x1A` 字节截断文件哈希。
3. **TOCTOU 符号链接穿越**：先查 `path.is_symlink()` 再打开 `path` 存在竞态窗口，攻击者或并发操作可在间隙替换祖先目录。在 Linux/WSL2 上，`storage/assets.py` 通过钉扎的 `O_PATH | O_DIRECTORY | O_NOFOLLOW` 描述符逐级遍历目录（既能合法穿过 `0o111` 仅执行权限的祖先目录，又保证零 FD 泄漏），并通过 `dir_fd` 配合 `O_NOFOLLOW | O_NONBLOCK` 打开文件；在 Windows 上补充 reparse-point 检查与打开前后 `(st_dev, st_ino)` 身份核验。

## 纯叶校验器：在边界处收敛单一真源

边缘输入校验最常见的退化方式，是五个模块各自写一套略有不同的临时解析器。Ergora 把高风险边界解析收敛为极小、可复用的纯叶模块：

- **严格 URL 语法校验（`storage/urls.py`）**：纯标准库叶模块，被服务绑定、A2A 客户端、后端适配器与远端工单读取器共同复用。在调用 `urlsplit` 前直接拦截空白、C0/DEL/C1 控制字符（`\x00-\x1f`、`\x7f-\x9f`）、原始 `?` 或 `#` 分隔符、空端口或零端口（`:`、`:0`）、空 userinfo（`https://@host`）与非法主机名字符（如 `|`）。各调用方再在统一语法之上叠加各自的传输策略（强制 HTTPS、回环 HTTP 或带 `ProxyHandler({})` 的 SSRF IP 钉扎）。
- **安全 YAML 解析（`configuration/document_yaml.py`）**：统一替代 Skill frontmatter、包清单与 Autopilot 配置档里的裸 `yaml.safe_load`。它惰性导入 PyYAML，禁用锚点与别名（消灭 YAML 别名炸弹），拒绝重复键与解码后 NUL 字节，并限制嵌套深度与总节点数。
- **ECMA-262 严格 JSON Schema（`configuration/validation.py`）**：Python `re` 引擎默认允许 `$` 匹配尾随换行符（例如 `"run-1\n"`），会静默放过标准 `jsonschema` 的 `^...$` 正则。`StrictValidator` 用单遍 $O(N)$ 线性扫描把字符类外的未转义 `$` 重写为 `\Z`（避免对 `4,096 * "["` 等病态输入触发二次方回溯），并在显式 Draft 2020-12 `$schema` 子校验器中保持同等严格度。
- **加固 Git 子进程（`storage/git.py`）**：所有 Git 调用统一清洗宿主 `GIT_*` 环境变量、设置 `GIT_NO_LAZY_FETCH=1`，并附加 `-c core.fsmonitor=false -c core.hooksPath=<devnull> -c protocol.allow=never` 与显式超时——彻底阻断不可信仓库通过 `.git/config` 执行任意命令或在离线校验期暗中联网。

## 时钟、进程、GPU 与两类截然不同的锁

真实多卡宿主机总会击碎单元测试里的理想假设：NTP 会把墙钟往回调、Linux 会复用 PID、子进程派生的孙代 GPU 进程会在父进程退出后继续存活，而慢速网络 RPC 会饿死操作者的 `STOP` 指令。

### 单调时钟 + 启动标识域（`runtime/budget_clock.py`）

墙钟时间（`time.time()`）会因校时或迁移跳变。Ergora 把预算和属主回执链绑定到**单调时钟域 + 操作系统 boot ID + 时间命名空间**。预算在任务诞生时即不可续期：重启工作进程、重跑或交接都绝不能把已耗尽的时间或尝试配额重置回满。

### 协作式 GPU 池与 subreaper 守卫（`runtime/gpu_pool.py`、`runtime/gpu_guard.py`）

在共享多卡机器上，普通锁文件无法保证被杀掉的训练任务真的释放了显存。Ergora 用两层协作机制解决这一问题（见 [ADR 0009](../architecture/decisions/0009-local-gpu-pool-ownership-and-subreaper-guard.md)）：

- **本地 GPU 会话守护进程（`gpu_pool.py`）**：通过带 `SO_PEERCRED` 对端身份校验的 Unix 域套接字发放独占 GPU 租约，底层配合 `O_EXCL`/`O_NOFOLLOW` 原子日志与不确定写回读恢复。
- **Subreaper 进程守卫（`gpu_guard.py`、`processes.py`）**：跨全部 `/proc/{pid}/task/*/children` 线程枚举后代进程，发信号前核验 PID 身份，并在确认 GPU 真正释放后才归还租约——杜绝孤儿计算进程偷偷占满显存。

### 短元数据锁与操作系统权能围栏锁

Ergora 在并发治理中总结出一条极关键的区分：**并非所有文件锁的职责都相同**：

| 锁类型 | 典型位置 | 正确的持锁生命周期 | 设计原因 |
|---|---|---|---|
| **短元数据锁** | Temporal 或 HTTP 远端调用前后的SQLite 运行事务及本地意图或回执锁 | 拿锁 -> 同步读写本地 intent -> **在任何 `await` 或网络 RPC 前释放锁** -> 返回后短暂拿锁 CAS 提交回执 | 跨 15 秒 HTTP 或 Temporal RPC 持续持阻塞锁会饿死并发 `status` 读取，甚至导致紧急人工 `STOP` 报 `BlockingIOError`。 |
| **进程守护锁** | `improvement/kernel.py` 中继承的进程守护文件描述符 | 在持有原生进程及清理期间保留 |

明确区分这两类锁，才能同时避免“锁太宽导致阻塞停机”与“误拆围栏锁导致竞态失控”两种极端错误。
