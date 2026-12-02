# 可观测框架设计（作业 3）

版本 v1（2026-12-01）。本文说明 IdeaFlow 工作流的可观测框架：观测什么、数据怎么落、怎么回放、怎么复盘。原型在 `modules/visualization`，数据由编排器和需求模块产生。

## 1 目标与边界

- 目标：整个工作流不是黑盒。任意时刻能回答三个问题——现在到哪一步、这一步做了什么、当时依据是什么；事后能回到任意时点复盘。
- 边界：首版只保证「执行段」可以按事件回放；需求段（讨论、快照、草案、评审、规格）提供**版本追溯**和事件列表，不做逐帧回放。
- 非目标：不替代日志平台，不做分布式追踪，不做指标告警。

## 2 观测模型

三层数据，全部落盘在运行目录：

| 层 | 产物 | 内容 | 谁写 |
| --- | --- | --- | --- |
| 事件流 | `events.jsonl` | 每条事件有 `seq`、`ts`、`actor`、`object_type`、`object_id`、`action`、`detail` | 编排器 |
| 证据 | `artifacts/ART-xxxx/evidence.json` | 命令、退出码、输出末尾、耗时、环境、产物哈希 | 编排器 |
| 快照 | `replay/seq-xxxxxx.json` | 每个事件之后的状态（任务、阶段、交付） | 编排器 |

需求侧另有：`discussion/<run>/events.jsonl`（讨论事件）、`snapshot.vN.json`、`spec.vN.json`（版本）。

### 2.1 事件分类

| 类别 | 例子 | 用途 |
| --- | --- | --- |
| 生命周期 | `created`、`graph_built`、`task_dispatched`、`task_started`、`task_finished` | 进度与时间线 |
| 执行 | `task_codegen`、`evidence_recorded`、`task_failed`、`task_retried` | 证据追溯 |
| 人工 | `human_gate_entered`、`human_gate_exited`、`decision_recorded`、`task_reopened` | 交互留痕 |
| 变更 | `change_submitted`、`change_confirmed`、`replan_done` | 影响面复盘 |
| 交付 | `delivery_created`、`delivery_confirmed`、`delivery_rejected` | 交付结论 |

## 3 观测点

| 阶段 | 观测点 | 界面 |
| --- | --- | --- |
| 讨论 / 快照 / 草案 / 评审 / 规格 | 讨论事件、快照版本、规格版本、审计计数 | 阶段页 + 版本标签 |
| 任务计划 | 任务数、估时、评审问题、计划版本 | 任务表 + 顶栏状态 |
| 依赖编排 | 边类型、分层、关键路径、图编辑 | 依赖图 |
| 执行 | 任务状态、命令、退出码、耗时、产物文件 | 执行页 + 代码预览 |
| 交付 | 三态清单、人工等待、运行总结 | 交付页 |

## 4 回放与复盘

- **回放**：`GET /api/replay?seq=N` 返回该事件之后的状态；页面按 `seq` 截断事件、阶段和检查器，任务状态、交付状态随之回退。
- **缺失快照**：向前回退最多 8 个序号，避免“点了没反应”。
- **复盘**：终态出 `summary.json`（耗时、人工门等待、覆盖率、失败清单）；运行对比留在后续版本。
- **需求段追溯**：快照与规格的每次编辑升版并保留旧版（`snapshot.vN.json` / `spec.vN.json`），页面标出 `v1 → v2`。

## 5 执行交互

| 交互 | 触发点 | 写入 |
| --- | --- | --- |
| 批准 / 退回计划 | 计划待批 | `decision_recorded` |
| 放行 / 重试 / 跳过失败任务 | 任务失败门 | 决策记录 + 重试 |
| 暂停 / 恢复 | 运行中的任务 | 事件流 |
| 重新打开任务 | 执行页终态任务（交付前） | `change_submitted` → 任务回 pending |
| 变更请求 | 计划/执行页「变更」 | 影响面分析 + `replan_done` |
| 编辑需求条目 | 快照页 | 规格升版 + 重新审计 |
| 回答人工问题 | 规格待决策 | `answer.vN.json` |
| 确认 / 退回交付 | 交付待确认 | `delivery_confirmed` |

所有人工操作都带操作者（`human:web`）和理由，进决策记录，供复盘。

## 6 不变量

1. 没有证据不得判 `passed`：`cmd:` 真跑且退出 0 才是通过，生成和人工确认一律 `unverified`。
2. 已终态的任务不能改依赖；要改先「重新打开」，旧证据归档为 `evidence.vN.json`。
3. 交付确认后不再接受任务变更，返工走新的一次运行。
4. 回放只读，任何写操作在回放模式被禁用。

## 7 已知缺口

| 缺口 | 影响 | 下一步 |
| --- | --- | --- |
| 需求段不能逐帧回放 | 只能看最终态和版本历史 | 需求事件接进统一时间线 |
| 没有运行对比 | 两次运行差异要人工比对 | 对比视图（summary + 事件） |
| 确认点固定三道 | 不能按项目配置暂停策略 | 流程配置（阶段 / 门禁开关） |
| 事件 schema 未固化 | 前端按字段渲染，缺契约约束 | 事件 schema 纳入 contracts |

## 8 实现位置

- 编排器：`modules/orchestrator/python/agent.py`（`emit`、`_record_evidence`、`_checkpoint_replay`、`replay`、`summary`）
- 需求模块：`modules/requirements/ideaflow/specflow.py`（讨论事件、规格版本）
- 前端：`modules/visualization/web/`（阶段页、回放条、证据预览）
- 契约：`contracts/v2/`（event / evidence / summary / plan）
