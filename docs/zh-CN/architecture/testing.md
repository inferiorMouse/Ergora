# 验证源码及已安装的 wheel

[English](../../architecture/testing.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 源码治理

运行 `python -m pytest tests/test_repo_governance.py tests/test_architecture_boundaries.py`。这些测试检查公开文件卫生、双语文件与链接、CLI 对应关系、写入归属、Ruff/Pyright 目标及顶层包无环约束。图和作业测试覆盖 STOP、有界轮次、原 ID 恢复与执行器清理。提示词测试比较实际共享字节与逐次尝试的测量值。[源码地图](module-map.md)

`tests/architecture/sloc_ratchet.json` 只列出超过 600 行的生产模块。计数包含文档字符串，排除空行和纯注释行。已拆分模块沿用的 Ruff 复杂度例外由 `complexity_ratchet.json` 按函数和规则逐项限定。指标降低时同步收紧上限，达标后移除对应记录。

## 已安装 wheel 的验证

在干净且已提交的检出目录安装构建依赖后，运行：

```bash
python scripts/ci/build_wheel.py --verify-reproducible --outdir dist
python scripts/ci/qualify.py run-local --wheel dist/ergora-0.2.0-py3-none-any.whl --outdir ../qualification
```

使用全新的验证目录，将产物放在受版本控制的源码之外。两次独立构建归档同一提交，固定构建时间和哈希种子并比较 SHA-256。清单记录 wheel 条目及工具版本。验证器在新环境安装指定 wheel 和扩展依赖，将每组测试绑定到同一 wheel，并把 Linux 各组测试节点的并集与一次独立的完整收集进行比较。检查证据包、各组结果、平台跳过项及静态检查日志。

## 站点与平台检查

安装文档扩展依赖后，`mkdocs build --strict` 构建两种语言。可移植性 CI 在 Linux 和 Windows 上验证同一 wheel。本地 Linux 运行只记录实际覆盖的平台和服务。
