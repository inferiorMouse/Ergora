# 5. 执行、隔离与验证保真度

[English](../../design/execution-and-data-plane.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计概览](overview.md)

图已经结束时，远端作业可能仍占用硬件。验证器读到了正确的候选，内核却可能缺少必要的隔离能力。要理解“通过”的含义，先看运行了哪个组件、它能访问什么，以及检查实际能暴露哪种故障。

## 长操作中的有界执行图

独立图和带检查点的 Autopilot 共用 [`run_round` 与 `run_window`](../../../src/ergora/graph/kernel.py)。内核结算已完成的工作，在全局和祖先并发上限内预留就绪节点。调用者提供预留、派发和结算逻辑。协调者在放行已预留的批次前，再检查期间完成的工作和 STOP。分开这些职责，两类调用者就能共享调度逻辑，持久尝试记录的决定权仍归原所有者。

[`LoopNode`](../../../src/ergora/graph/loop.py) 在无环图外包一层循环，轮次上限必须为正。STOP 优先。有限指标满足 `at_least` 或 `at_most` 目标时可提前结束。把反馈边直接放进 DAG 会使轮次何时结束、还剩多少预算、哪个候选产生了测量变得难以判断。[有界轮次](../training/controllers.md)

## 根据授权选择隔离方式

只读角色声明约束不了任意原生代码。[验收启动器](../../../src/ergora/autopilot/workspace/execution/sandbox.py)根据准入命令和固定标识确定配置，再检查宿主。内核可能移植了新特性，也可能禁用某些能力，因此要探测实际可用的 [Linux Landlock ABI](https://docs.kernel.org/userspace-api/landlock.html)。

| ABI | 首次引入的上游内核 | 内核新增能力 |
|---|---|---|
| 1 | 5.13 | 读取、写入、执行等文件系统访问控制 |
| 2 | 5.19 | `REFER` 控制跨目录链接和重命名 |
| 3 | 6.2 | `TRUNCATE` 截断控制 |
| 4 | 6.7 | TCP 绑定与连接限制 |
| 5 | 6.10 | `IOCTL_DEV` 设备控制 |
| 6 | 6.12 | 限定信号和抽象 Unix 套接字的作用域 |

表中列出的是内核能力。[运行时](../../../src/ergora/runtime/landlock.py)采用截至 ABI 3 的文件系统掩码，在 ABI 4 及以上选择 TCP 控制。探测到更高的 ABI，不能说明已使用后续新增的权限。

- **`strict_acceptance`** 对任意候选代码要求 ABI 4 或更高版本。Landlock 限制 TCP 绑定与连接，并配合 seccomp。较旧的内核无法通过这条路径的准入。
- **`read_only_detached`** 允许固定身份的隔离式 Python 打包器将分离出来的材料作为数据检查。它没有可写授权，不能获得测量权限。需要临时文件的命令即使在检查模式下也可能失败。
- **`pinned_offline_verifier`** 是单独的只读验证路径，验证器身份固定，只处理获准的验证输入。在 ABI 1 至 3 上，这两种窄用途配置使用 `landlock_v1_seccomp`，由 seccomp 强制实施网络限制。宿主支持时，两者都保留 ABI 4 的 TCP 控制。

启动器把确认信息与策略和实际控制措施绑定。记录探测到的 ABI、选定的最低版本、掩码和可写授权，就能在检查时核对当时真正生效的措施。为了让打包成功而放宽任意代码隔离，会改变每一次候选检查的安全性。[内核测试](../../../tests/test_landlock.py)

## 派发后谁负责作业

命令作业需要选定的根请求、Shell 权限和显式工具授权。[`JobRunner`](../../../src/ergora/runtime/jobs/contract.py) 将提交、观察、取消与产物读取分开。按键查找是附加的恢复能力。本地执行监督进程树。Kubernetes 通过原批处理作业的 UID 追踪它和所属 Pod，因为名称可以复用。

在 Linux 上，[子进程收割器](../../../src/ergora/runtime/process/subreaper.py)可以接管成为孤儿的后代。只等待父进程会漏掉孙进程。监督者必须停止自己拥有的进程，回收并报告清理结果。GPU 工作的租约所有者还需要释放证据。请求取消、进程退出和可以安全复用是三个不同的事实。

## 谁能报告测量结果

概念上的 `WAITING_EXTERNAL` 在[操作日志](storage-and-identity.md)中序列化为 `waiting_external`。远端试验由宿主预留操作，冻结配置，再调用已准入的 [`MeasurementProvider`](../../../src/ergora/autopilot/policy/_types.py)。执行者无权指定采集器、句柄或回执。

`submit` 结果不确定时，[测量恢复逻辑](../../../src/ergora/autopilot/state/_measurements.py)用原键执行 `lookup`。找不到句柄，发送就仍未决。`collect` 可以报告尚未完成。收到终态结果后，宿主先核对原始句柄、键和冻结契约，再封存验证器输入。`cancel` 必须交代清理情况。固定身份的本地验证器则直接作为受监督的本地操作运行。通用作业观察不能替代任一路径。

## 验证保真度阶梯

选择仍能保留失效机制的最低成本测试。更高层级回答额外的问题。

| 层级 | 证据 | 能暴露的故障 |
|---|---|---|
| 0 | 单元测试、模拟和中断注入 | 重复请求让同一决策生效两次。 |
| 1 | [静态 DAG 和写入所有权检查](../../../tests/test_architecture_boundaries.py) | 新增导入环，或调用者绕过受控写入口。 |
| 2 | [从已提交的归档构建 wheel](../../../scripts/ci/build_wheel.py)，可独立重建并比较摘要 | 未跟踪的输入或不确定的打包行为改变发行物。 |
| 3 | [已安装内容检查](../../../scripts/ci/run.py)，以及源码树外、`PYTHONPATH` 为空的端到端消费方测试 | 真实提供方工厂依赖源码树导入，或收到形状错误的配置。 |
| 4 | 目标内核、硬件与分布式负载，或在冻结的大型改动上运行真实审查者 | 慢进程、分配器压力或审查超时改变结果。 |

在第 3 级，[提供方加载器](../../../src/ergora/interfaces/terminal/measurement_provider.py)要求宿主导入路径排除可变工作区，传入配置时把字典作为一个位置参数。宽松的模拟可能漏掉这两个问题。空路径消费方测试单独执行，CI 的 pytest 运行器会提供自己的插件路径。

验证多节点加速时，应保持默认负载、拓扑、时钟条件、评分窗口和质量检查一致。配对比较时纳入最慢的进程。在同一阶段同时测量设备用量和分配器统计，将高干扰的性能剖析放在计时窗口外。验证[大型审查](coordination-and-parallelism.md)时，保留审查包、时限和独立缺陷裁定。较低层级通过后，这些边界仍待验证。[测试指南](../architecture/testing.md)
