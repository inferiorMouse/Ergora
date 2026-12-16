# ADR 0009：本地 GPU 池所有权、哨兵围栏与 Subreaper 守护协议

[English](../../../architecture/decisions/0009-local-gpu-pool-ownership-and-subreaper-guard.md) · 简体中文 · [文档索引](../../../README.zh-CN.md)

- **状态**：已采纳
- **日期**：2026-12-01

## 背景

在共享多 GPU 宿主机上运行训练实验时，必须防止并发作业重复占用同一 GPU，也必须防止超时、Worker 崩溃或操作员下发 `STOP` 指令后遗留孤儿 GPU 子孙进程继续占用显存。单纯依赖普通文件锁或 PID 文件在 PID 复用、非主线程派生的孙进程以及写入中途崩溃等场景下都会失效。

## 决策

1. **协作式本地 GPU 会话守护进程（`runtime/gpu/gpu_pool.py`）**：
   - 每个 GPU 会话由唯一池所有者负责，通过 Unix 域套接字配合 `SO_PEERCRED` 对端身份校验、生命周期级 `flock`、原子 `O_EXCL`/`O_NOFOLLOW` 日志与历史哨兵文件以及不确定写入的回读恢复机制，统一协调独占式 **GPU 租约（GPU Lease）**。
   - `runtime/` 与 `storage/` 及全部上层领域包保持完全解耦；日志持久化完全基于自包含的标准库原子原语实现。
2. **Subreaper 进程守护者（`runtime/gpu/gpu_guard.py`、`runtime/process/processes.py`）**：
   - 有界训练作业在专用 **GPU 守护者（GPU Guard）** 下运行，强制执行单调时钟截止时间，遍历全部 `/proc/{pid}/task/*/children` 线程枚举完整子孙进程树，发信号前核验 PID 身份，并在清除租约前确认 GPU 已真正释放（通过 NVML 或无残留进程检查）。
   - 清理回执（`process-cleanup.json`）采用原子写入（`mkstemp` + `0o600` `fchmod` + `fsync` + `os.link` + 父目录 `fsync`），确保守护进程即便中途崩溃也不会留下半残的清理证明。

## 影响

- 无需依赖外部集群调度器即可在本地验证 GPU 租约记账与进程清理不变量；代价是依赖 Linux 特有的 `/proc`、`flock` 与 subreaper 语义（在非 Linux 宿主机上提供显式能力检测）。
- 应答丢失或所有者崩溃时，租约会转入显式不确定状态，必须经回读对账后处理，而不会盲目重新准入。
