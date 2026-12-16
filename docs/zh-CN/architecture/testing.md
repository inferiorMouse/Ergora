# 验证源码及已安装的 wheel

[English](../../architecture/testing.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 源码治理

运行 `python -m pytest tests/test_repo_governance.py tests/test_architecture_boundaries.py`。这些测试检查公开文件卫生、双语文件与链接、CLI 对应关系、写入归属、Ruff/Pyright 目标及模块、目录和顶层包的无环约束。图和作业测试覆盖 STOP、有界轮次、原 ID 恢复与执行器清理。提示词测试比较实际共享字节与逐次尝试的测量值。[源码地图](module-map.md)

`tests/architecture/sloc_ratchet.json` 只列出超过 600 行的生产模块。计数包含文档字符串，排除空行和纯注释行。已拆分模块沿用的 Ruff 复杂度例外由 `complexity_ratchet.json` 按函数和规则逐项限定。指标降低时同步收紧上限，达标后移除对应记录。

## 从单点故障扩展到同类场景

先把事故的原始输入固定为一条具名用例，选能触发故障且成本最低的真实调用入口。用可读的 DAMP 构造器隐藏无关准备步骤，让关键参数留在用例中。例如，将一次回滚重放故障扩展为参数化矩阵，分别检查重复请求、轮次冲突和无效轮次。保留真实 CLI 解析和进程清理测试。

实现从 `1 -> 2 -> N` 扩展时，对所有同类实现运行同一套契约测试，并让替身通过真实接口的契约检查。差分测试用独立参考模型或手算结果判定。输入组合复杂且存在清晰不变量时再用 Hypothesis，限制样本数和数据规模，固定时钟与随机种子，保留触发故障的确切样本。

## 删除测试前核对六类风险

逐项列出保留的测试及其独立判定依据，证明原故障仍会使测试失败。缺少等价覆盖时保留原用例。

1. 崩溃、内存耗尽、回滚或部分写入后的恢复。
2. 并发冲突与 STOP 竞态。
3. 不可信或畸形输入跨越边界时的拒绝行为。
4. 在用的持久化格式和通信格式。
5. 数值与分布式不变量。
6. 已固定原始输入的事故复现。

## 隔离可变状态

每个测试工作进程可以预先准备一份只读的不可变输入。每个用例在独立的临时目录创建可写状态。禁止克隆可变 SQLite 数据库、WAL、锁或授权。用真实初始化流程重新创建它们，结束时回收本用例启动的进程。

## 源码机械检查

`test_suite_hygiene` 将测试源码与临时基线 `tests/architecture/test_hygiene_baseline.json` 精确比较。新增、增量和过时记录都会失败。清理时同步下调数量或删除条目，禁止补录或调高。

- 普通与异步 `test_*` 函数新增时最多 150 行。已有 151 至 250 行的用例按文件和符号登记。所有测试上限均为 250 行。
- 按文件和目标统计 `patch`、`patch.object`、`monkeypatch.setattr` 及其上下文别名对生产代码私有符号的字面量补丁。同文件辅助函数与双下划线特殊方法除外。已审查的系统调用和并发故障注入仍计数。
- 对 `ValueError`、`TypeError`、`RuntimeError`、`OSError`、`Exception`、`BaseException` 中任一类型（含异常元组），`pytest.raises` 应指定准确的 `match=` 或捕获并读取异常，核实拒绝原因。任何异常均禁用 `""`、`".*"`、`".+"`、`"^.*$"`、`"^.+$"` 这五种匹配。Ruff 的 `PT011` 仅对最后两类异常要求匹配。
- `xfail_strict` 让意外通过的预期失败用例触发失败。把可选依赖的跳过条件放在单独的集成测试内，确保核心检查始终运行。

## 已安装 wheel 的验证

在干净且已提交的检出目录安装构建依赖后，运行：

```bash
python scripts/ci/build_wheel.py --verify-reproducible --outdir dist
python scripts/ci/qualify.py run-local --wheel dist/ergora-0.2.0-py3-none-any.whl --outdir ../qualification
```

使用全新的验证目录，将产物放在受版本控制的源码之外。两次独立构建归档同一提交，固定构建时间和哈希种子并比较 SHA-256。清单记录 wheel 条目及工具版本。验证器在新环境安装指定 wheel 和扩展依赖，将每组测试绑定到同一 wheel，并把 Linux 各组测试节点的并集与一次独立的完整收集进行比较。检查证据包、各组结果、平台跳过项及静态检查日志。

## 站点与平台检查

安装文档扩展依赖后，`mkdocs build --strict` 构建两种语言。可移植性 CI 在 Linux 和 Windows 上验证同一 wheel。本地 Linux 运行只记录实际覆盖的平台和服务。
