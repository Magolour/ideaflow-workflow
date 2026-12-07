# 成员 2 接口：需求编辑与共识矩阵

本文件只描述成员 2 负责的后端接口与数据字段，不涉及页面实现。

## T-07：单条需求编辑

```http
PATCH /api/spec/item
Content-Type: application/json
```

请求：

```json
{
  "run_id": "20261128-120000-spec-campus-books",
  "item_id": "R-01",
  "text": "学生可以发布二手教材，并上传最多三张照片",
  "actor": "成员2",
  "expected_version": 1,
  "expected_hash": "可选，当前规格内容哈希"
}
```

响应：

```json
{
  "run_id": "20261128-120000-spec-campus-books",
  "item": {"id": "R-01", "text": "学生可以发布二手教材，并上传最多三张照片"},
  "spec_id": "SPEC-001",
  "version": 2,
  "hash": "新的规格哈希",
  "snapshot_version": 2,
  "snapshot_hash": "新的快照哈希",
  "status": "draft",
  "audit": {"counts": {"blocking": 0, "total": 0}}
}
```

规则：

- 只允许 `type=requirement` 的条目；
- 只改 `text`，不支持批量；
- `expected_version` 与当前规格版本不一致返回 `409 STALE_VERSION`；
- 旧 `spec.v1.json`、`snapshot.v1.json` 保留，新版本追加；
- 修改后自动重跑审查，状态为 `draft` 或 `blocked`，不自动确认。

错误码：

| HTTP | code | 含义 |
| --- | --- | --- |
| 404 | `UNKNOWN_RUN` | 运行不存在 |
| 404 | `UNKNOWN_ITEM` | 条目不存在 |
| 409 | `STALE_VERSION` | 版本或哈希过期 |
| 422 | `NOT_EDITABLE` | 不是需求条目 |
| 422 | `INVALID_TEXT` | 空文本或超过 500 字 |

页面调用方应在 409 后刷新 `/api/job`，不要自动重试旧版本。

## T-17：共识矩阵

`GET /api/job?id=<job_id>` 的 `result` 中新增可选字段：

```json
{
  "consensus_matrix": {
    "options": [
      {"id": "OPT-A", "key": "A", "name": "最小可交付闭环"}
    ],
    "roles": [
      {"id": "ba", "name": "需求分析"}
    ],
    "cells": [
      {
        "role": "ba",
        "role_name": "需求分析",
        "option": "OPT-A",
        "option_key": "A",
        "stance": "agree",
        "reason": "范围可控",
        "condition": ""
      }
    ],
    "support": [
      {"option": "OPT-A", "ratio": 0.83}
    ]
  }
}
```

说明：

- 只追加字段，不改已有 `options`、`decisions`、`objections`；
- `reason`、`condition` 缺失时返回空字符串；
- 没有候选方案时 `options`、`cells` 为空数组；
- 页面缺失该字段时显示「未提供」，不要自行构造。

## `/api/job` 稳定性

已有字段保持不变：

```text
job.id
job.state
job.flow
job.idea
job.constraints
job.logs[]
job.elapsed_ms
job.error
job.result
```

新增字段只允许追加。成员 5 只依赖以上字段和 `consensus_matrix`，不读取未承诺字段。

## 第 14 条：讨论等待与答复

### 状态

```text
running → awaiting_human → running → done
                │
                └─ 阻断项答完（可选项答完或点继续）后，同一 run_id 继续
```

`GET /api/job?id=` 新增可选字段：

```json
{
  "state": "awaiting_human",
  "state_version": 2,
  "can_continue": false,
  "pending_questions": [
    {"kind": "question", "id": "Q-001", "text": "谁验收？", "blocking": true,
     "source": "clarify", "round": 0, "options": [], "if_undecided": "未知，按假设继续"},
    {"kind": "question", "id": "Q-004", "text": "是否要导出报表？", "blocking": false,
     "source": "ba", "round": 2, "options": [], "if_undecided": "未知，按假设继续"},
    {"kind": "objection", "id": "OBJ-003", "text": "支付通道不可用", "blocking": true,
     "source": "discussion", "round": 2, "severity": "blocking",
     "consequence": "无法闭环", "if_undecided": "阻断不解除，讨论无法收敛"}
  ],
  "answered_questions": [
    {"question_id": "Q-001", "answer": "产品负责人", "actor": "成员5",
     "option": "", "created_at": "2026-12-05T16:00:00", "state_version": 2}
  ]
}
```

待处理清单按「阻断项 → 可选项」排列，两类都在同一个列表里，都有答复位置：

| `kind` | 含义 | 是否必须答复 |
| --- | --- | --- |
| `question` + `blocking: true` | 首轮澄清里没有答复就无法继续的问题 | 必须 |
| `question` + `blocking: false` | 讨论过程中追加的待澄清问题 | 可选，答不答都继续 |
| `objection` | 需要人裁决的阻断异议（`severity=blocking`） | 必须 |

### 提交答复

```http
POST /api/job/answer
Content-Type: application/json
```

```json
{
  "job_id": "f00dc982da1e",
  "question_id": "Q-001",
  "option": "",
  "answer": "产品负责人",
  "actor": "成员5",
  "expected_state_version": 1
}
```

`option` 与 `answer` 至少一个；`objection` 只接受 `answer`（裁决意见）。成功后返回 `state_version`、`question` 和最新 `job`。

一次请求只提交一项：每次答复都会让 `state_version` 加一，用旧版本号提交第二项会被判 `STALE_STATE`。页面按「提交一项 → 重新读 `/api/job` → 用新版本号提交下一项」的顺序走即可；批量的写法需要客户端自己递增版本号。

### 继续

只剩可选项时，可以不再逐条答复，直接放行：

```json
{"job_id": "f00dc982da1e", "action": "continue", "expected_state_version": 4}
```

- 阻断项没答完时返回 409 `BLOCKING_UNANSWERED`；
- 没有可选项时不必调用：最后一个阻断项答完会自动继续。

错误码：

| HTTP | code |
| --- | --- |
| 404 | `UNKNOWN_JOB` |
| 409 | `JOB_TERMINAL` |
| 409 | `STALE_STATE` |
| 409 | `STALE_QUESTION` |
| 409 | `QUESTION_ALREADY_ANSWERED` |
| 409 | `NOT_AWAITING` |
| 409 | `BLOCKING_UNANSWERED` |
| 400 | `INVALID_OPTION` |
| 400 | `INVALID_BODY` |

### 留痕

同一次运行目录新增：

```text
answers.v1.json
answers.json
```

`run.json` 与 `flow.json` 追加 `answered_questions`，`manifest.json` 的 `files` 与 `extras` 同步补齐。
澄清问题记 `question_answered` 事件与 `human` 决策；异议记 `objection_resolved` 事件，`decisions` 记人工裁决。重复提交不覆盖首条记录。

### 开关

- 页面请求带 `"await_answers": true` 时启用等待；
- 未带时保持原语义：未答阻断按假设继续；
- CLI/既有测试默认不启用。

### 前端接入

两个页面都已经有答复入口，不需要再补：

| 页面 | 位置 | 行为 |
| --- | --- | --- |
| 需求模块自身页面 | `modules/requirements/ideaflow/web/app.js` 的 `renderPendingQuestions` | 暂停时整块渲染待处理清单，逐项提交，底部「继续讨论」 |
| 统一工作台 | `modules/visualization/web/app.js` 的 `pendingHumanCard` | 讨论页顶部渲染同一份清单，点「答复 / 裁决并关闭」弹窗提交，可选项出现「继续讨论」 |

统一工作台只读 `/api/job` 不发起需求任务，答复走 `POST /api/job/answer`；聚合层 `ROUTES` 按前缀匹配 `/api/job`，`/api/job/answer` 已被覆盖，代理不需要改动。
答复会递增 `state_version`，所以页面每答一项都要重新读 `/api/job` 再答下一项。

## 交接样例

`contracts/examples/spec.input.sample.json`：

- `review.status = approved`，状态 `confirmed`；
- 3 个模块，`M-02 → M-01`、`M-03 → M-02`；
- `M-03.write_paths = ["eval/arith_check.py"]`；
- `M-03.acceptance_items` 含独立一项 `cmd: python eval/arith_check.py`；
- 可直接通过 `spec_gate.validate_spec_review`。

### 等待超时

启动参数：

```text
python -m ideaflow.server --answer-timeout 300
```

请求体也可带：

```json
{"await_answers": true, "answer_timeout": 300}
```

超时后：

- 未答阻断澄清项按「未知，按假设继续」收尾；
- 未裁决阻断异议按「超时未裁决，按假设继续」关闭；
- 事件记录 `question_timeout` / `objection_timeout`；
- 不永久阻塞工作线程。

### 已答历史

`GET /api/job` 的 `answered_questions` 在刷新后仍保留；工作台讨论页显示已提交的答复、提交人和时间。

### 澄清选项

`pending_questions[]` 中的 `kind=question` 现在带 2–3 个可直接选择的 `options`：

```json
{"key": "A", "text": "固定参数形式"},
{"key": "B", "text": "单个表达式字符串"},
{"key": "C", "text": "暂不确定，按假设继续"}
```

工作台直接渲染为按钮，点击即提交：

```json
{"question_id": "Q-001", "option": "A", "answer": "固定参数形式"}
```

仍保留「自定义答复」输入框，用于选项不合适时自由填写。
