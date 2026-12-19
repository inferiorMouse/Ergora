# ADR 0008：子包拓扑、包级环路棘轮与权威写所有权门禁

[English](../../../architecture/decisions/0008-subpackage-topology-and-write-ownership-gates.md) · 简体中文 · [文档索引](../../../README.zh-CN.md)

- **状态**：已采纳（取代 [ADR 0002](https://github.com/inferiorMouse/Ergora/blob/c973f70a50f32ee579242a8a2d60895df9aad2e1/docs/zh-CN/architecture/decisions/0002-static-boundaries.md)）
- **日期**：2026-12-01

## 背景

当 Ergora 从最初的 27 个扁平模块（[ADR 0002](https://github.com/inferiorMouse/Ergora/blob/c973f70a50f32ee579242a8a2d60895df9aad2e1/docs/zh-CN/architecture/decisions/0002-static-boundaries.md)）演进为分布在 13 个职责子包（`agents`、`campaigns`、`configuration`、`definitions`、`development`、`improvement`、`interfaces`、`issues`、`native`、`operations`、`runtime`、`storage`、`training`）中的 140 个第一方模块后，仅保证文件级无环已不足以阻止子包纠缠成包含 10 个子包的强连通分量（SCC），也无法防止适配器绕过单一所有者的写操作网关。

## 决策

1. **严格守护基础层与传输层**：
   - `storage/` 与 `runtime/` 保持为无环基础层，对其他 Ergora 子包保持零出边依赖；`tests/test_architecture_boundaries.py` 列出的基础模块保持纯标准库实现。
   - `interfaces/` 保持为最顶层传输层；任何领域模块或应用模块均不得导入 `ergora.interfaces` 或 `ergora.__main__`。
   - 一方模块不得导入参考平台内部模块。
2. **强制执行单调收紧的包级环路与 SCC 棘轮**：
   - `tests/test_repo_governance.py` 构建顶层包依赖图并计算 Tarjan 强连通分量（SCC），严禁新增任何二元或三元及以上的包级环路，并随着反向依赖边被逐一切断而单调缩减 `ALLOWED_LEGACY_PACKAGE_CYCLE_PAIRS`（`15 → 10`）与 `ALLOWED_LEGACY_SCC_PACKAGES`（`10 → 9`，已将 `native/` 从 SCC 中解耦）。
   - 严禁通过动态调用 `importlib.import_module` 偷渡反向依赖以绕过静态边界检查。
3. **通过 AST 门禁守护单一所有者的权威写入入口**：
   - `tests/test_architecture_boundaries.py` 中的 `_AUTHORITATIVE_WRITE_GATES` 限制登记文件发布、候选检查授权与取消、工单回写和离线备份的调用方，检查直接、相对、别名、动态、`getattr` 和通配符访问。

## 影响

- 架构漂移会在本地与 CI 单元测试中快速失败（约 2 秒），无需引入外部依赖图分析器。
- 每消除一条历史包级环路，即可缩减棘轮元组以永久锁定治理成果。
- 每当新增产生外部副作用或变更工作流状态的写网关时，都必须在 `_AUTHORITATIVE_WRITE_GATES` 中声明其唯一受权调用方。

本决策中的数量与写入入口反映当时的拓扑。[当前模块地图](../module-map.md)
