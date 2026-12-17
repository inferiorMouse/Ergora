# ADR 0007：Agent Harness 门禁与双层文档标准

[English](../../../architecture/decisions/0007-agent-harness-and-two-tier-documentation.md) · 简体中文 · [文档索引](../../../README.zh-CN.md)

- **状态**：已采纳（更新于 `2026-12-01`）
- **日期**：2026-11-30

[现行测试规范](../testing.md)已取代下文的历史体积与复杂度限制。状态更新宜简洁，篇幅与格式由作者根据内容决定。

## 背景

在 Ergora 的多 Agent 协同开发过程中，反复暴露出四类典型故障模式：

1. 启动上下文污染：`docs/PLAN.md` 一度膨胀至 `567 KB`，导致全新 Agent 会话在开始执行前需要耗费数分钟读取历史记录。
2. 人工难以阅读的交接文档：`docs/HANDOFF.md`（`95 KB`）将高层决策与原始 SHA 前缀、字节数、毫秒级耗时及重复声明混杂在一起。
3. 缺少确定性的 Lint、类型与复杂度门禁：`pyproject.toml` 未配置 Ruff 或 Pyright，导致代码检查告警与巨型函数在无感中持续累积。
4. 单体 CLI 分发与词汇漂移：`interfaces/cli.py` 膨胀出两个约千行的巨型函数（`parser()` 与 `main()`），同时词汇表定义也与实际运行术语产生偏离。

## 决策

1. **双层信息架构**：
   - **人类 30 秒决策层**：活跃状态与交接文档以简明结论、结构化表格和图示先行；活跃的 `AGENTS.md`（`<= 150` 行）、`PLAN.md`（`<= 16 KB`）与 `HANDOFF*.md`（`<= 6 KB`）保持紧凑精炼。
   - **机器审计层**：原始 SHA、字节体积、耗时统计与完整校验日志统一存放在证据目录（`.ergora/` 或交付记录目录）中，正文中仅通过链接引用。
2. **声明式 Agent 工具链与统一通用语言**：
   - 维护 `.agents/manifest.json`、`.mcp.json.example`、`.contextive/definitions.glossary.yml` 与[领域词汇表](../../GLOSSARY.md)（纯领域定义、不含实现路径）以及 `.vale.ini`。
3. **确定性零回归门禁**：
   - 在 `pyproject.toml` 中配置 `[tool.ruff]`（更深层的 `E/F/B/I/UP/SIM/RUF/S*/PLR*` 规则，`max-statements = 100`）、`[tool.pyright]`（默认 `basic` 模式 + 双环境 `standard` 模式下的 `PYRIGHT_STANDARD_TARGETS`）以及严格的 `[tool.pytest.ini_options]`，并与 `.github/workflows/quality-gates.yml` 中的工具版本锁定保持同步。
   - 在 `tests/test_repo_governance.py` 中强制执行全仓零 Ruff 违规（`ruff check src/ergora tests == []`）、零跨测试文件导入（禁止 `from test_* import`）、单调递增的复杂度清单 `CLEAN_COMPLEXITY_TARGETS`（`C901`、`PLR0911–0915`）、单调递增的严格类型清单 `PYRIGHT_STANDARD_TARGETS` 以及 CI 分片登记一致性校验。

## 影响

- 全仓 Ruff Lint 债务与跨测试导入债务均已归零，不再需要维护手工 Ruff 洁净文件白名单。
- 随着各模块逐步清理，复杂度洁净清单（`CLEAN_COMPLEXITY_TARGETS`）与严格类型清单（`PYRIGHT_STANDARD_TARGETS`）呈单调扩张。
- 不包含本地协作记录的洁净公开检出可直接通过全部治理检查。
