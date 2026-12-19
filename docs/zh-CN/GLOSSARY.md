# Ergora 领域词汇表

[English](../GLOSSARY.md) · 简体中文 · [文档索引](../README.zh-CN.md)

> **机器可读数据源**：[`.contextive/definitions.glossary.yml`](../../.contextive/definitions.glossary.yml)（兼容 Contextive LSP）。
> 这些领域术语对应的实现所有者见[模块地图](architecture/module-map.md)。

## 1. 消歧表（一词多义名词）

当同一规范或接口中同时出现多种领域含义时，应避免使用无修饰的歧义名词：

| 歧义基础名词 | 领域含义 | 标准术语 |
| :--- | :--- | :--- |
| `task` | 具有规划与审批生命周期的软件交付工作项 | **开发任务（Development Task）** |
| `task` | 后台 Worker 路由队列 | **任务队列（Task Queue）** |
| `run` | 单次已配置 Agent 调用 | **Agent 运行（Agent Run）** |
| `run` | 选定基准命令的执行 | **执行作业（Execution Job）** |
| `session` | 交互式 Agent 的持久化对话槽位 | **Agent 会话（Agent Session）** |
| `session` | 池级本地 GPU 所有权守护进程的生命周期 | **GPU 会话（GPU Session）** |
| `lease` | GPU 会话内针对单个作业的独占本地 GPU 分配 | **GPU 租约（GPU Lease）** |
| `workflow` | 用户编写的声明式专家图 | **工作流定义（Workflow Definition）** |
| `workflow` | 持久化后台编排执行实例 | **持久工作流（Durable Workflow）** |
| `job` | 具体的子进程或固定检查执行 | **执行作业（Execution Job）** |
| `candidate` | 正在审查或评测的拟议变更 | **代码 / 训练 / Skill 候选（Code / Training / Skill Candidate）** |
| `manifest` | 不可变的内容寻址描述清单 | **组合 / 评测 / 登记清单** |
| `intent / attempt / receipt` | 幂等副作用生命周期 | **意图（Intent，承诺）** → **尝试（Attempt，执行）** → **回执（Receipt，结果证明）** |
| `round` | 在轮数上限内执行一次冻结工作流体 | **自动驾驶轮次（Autopilot Round）** |

## 2. 核心运行概念

- **GPU 会话（GPU Session）**：本地协作式 GPU 池所有者的生命周期，负责协调准入、租约与关闭围栏（shutdown fence）。
- **GPU 租约（GPU Lease）**：在 GPU 会话内授予单个受权消费方的独占本地 GPU 预留，在释放或进程退出时回收。
- **GPU 守护者（GPU Guard）**：进程级 subreaper 与释放监视器，在清除租约前核实子进程已退出且 GPU 已释放。
- **工作单元（Work Unit）**：开发任务中彼此不相交的实现切片，分配给单一写入者并带有明确的依赖与验证边界。
- **任务契约（Task Contract）**包含任务冻结的输入、协作约定、项目约束和验收要求。
- **验收决策（Acceptance Decision）**：针对已完成工作单元或已测量候选的权威裁决，绑定已核实证据且独立于执行完成本身。
- **固定检查（Fixed Check）**：由操作员固定的只读验证检查，在审查或晋升前绑定到具体候选。
- **交接包（Handoff Packet）**：不可变的导出证据归档，在阶段或会话间传递，用于离线检查与回放。
- **回写（Writeback）**：幂等的外部跟踪系统变更（评论或标签），在发送前先落盘记录，并依据回执完成对账。
- **回读（Readback）**：在确认应答丢失后重新观测持久化状态，而非盲目重发启动或写入请求。
