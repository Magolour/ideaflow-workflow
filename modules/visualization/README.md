# 可视化模块（成员 5：工作台与可视化）

本目录是**唯一的交付界面**：三栏工作台 + 聚合代理。旧的 `modules/orchestrator/web/index.html`
与需求模块自带的页面保留只读，不再维护、不再作为演示界面（分工口径：所有界面操作进本页面）。

```
modules/visualization/
├── server.py             # 同端口托管页面 + 把两个上游代理到同源（解决无 CORS）
├── web/
│   ├── index.html        # 三栏骨架：顶栏 / 阶段导航 / 三视图 / 检查器 / 状态栏
│   ├── app.css           # 设计令牌（文档 4.8）：14/18/12px、8/4 圆角、状态色
│   └── app.js            # 数据层 + 流程/依赖图/看板 + 检查器 + 回放 + 图编辑
├── e2e_member5.py        # 真实双上游端到端联调脚本（7 个操作入口逐个跑）
├── demo_upstreams.py     # 双上游替身：上游没起时也能走查（字段按真实契约）
└── progress_fixture.py   # 早前的 Progress 契约夹具（保留，给成员 6 做断言用）
```

## 一、怎么跑

推荐直接从仓库根目录使用统一启动器（自动拉起需求 `8011` + 编排 `8012` + 工作台 `8080`）：

```bash
python start_ideaflow.py --mock          # 离线模式
python start_ideaflow.py                 # API 模型模式
python start_ideaflow.py --orch-backend cli --cli-config <本地配置.json>
```

也可以手动分进程启动：

```bash
# 1) 真上游
python modules/orchestrator/python/agent.py serve --port 8000 --out output/demo --mock
cd modules/requirements && python -c "from ideaflow.server import main; main(['--port','8001'])"

# 2) 聚合服务：页面与两个上游同源
python modules/visualization/server.py --port 8080 \
    --orchestrator http://127.0.0.1:8000 --requirements http://127.0.0.1:8001

# 浏览器打开
http://127.0.0.1:8080/?job=<需求模块 job_id>     # 本次会话
http://127.0.0.1:8080/?run=<运行目录名>           # 历史运行（/api/run）
```

上游没起时用替身（联调/走查专用，不进交付链路）：

```bash
python modules/visualization/demo_upstreams.py --orchestrator 8100 --requirements 8101
python modules/visualization/server.py --port 8080 \
    --orchestrator http://127.0.0.1:8100 --requirements http://127.0.0.1:8101
# http://127.0.0.1:8080/?job=JOB-20261126-01
```

## 二、代理路由（server.py）

| 上游 | 路径 |
| --- | --- |
| 需求模块（成员 2） | `GET /api/job`、`GET /api/job/events`、`GET /api/runs`、`GET /api/run`、`PATCH /api/spec/item`、`POST /api/spec/answer`、`POST /api/spec/confirm`、`POST /api/clarify`、`POST /api/generate`、`GET/DELETE /api/run`、`GET /api/download`、`GET /api/case`、`POST /api/llm/test` |
| 编排器（成员 1/3/4） | `GET /api/progress`、`POST /api/start`、`POST /api/import`、`POST /api/events`、`POST /api/graph/edit`、`GET /api/replay`、`GET /api/summary`、`GET /api/health` |
| 本服务 | `GET /api/agg/health`（一次问两个上游，供顶栏与状态栏） |

上游不在线返回 `502 {error:"UPSTREAM_UNAVAILABLE", message, details:{upstream,path}}`，
页面显示「需求模块不可用 / 编排器不可用」并给重试，不伪装成空数据。上游错误体原样透传。

## 三、页面结构（文档 3.5 / 4.x）

```
顶栏：项目/运行切换 · mode 徽标（Progress.mode） · 健康与同步 · 导出报告 · 新建运行

「新建运行」有两个入口，都在本页完成：

- 入口 1：填需求 → `POST /api/generate`（可带 live 与模型配置）→ 轮询 `/api/job` →
  `GET /api/start-from-run?run_id=...` 由代理把规格直接交给编排器（规格在服务端取、服务端提交，
  避免浏览器序列化后哈希校验误判）；
- 入口 2：选择或粘贴已审定的 JSON / 需求模块导出的 Markdown →
  `POST /api/validate-spec` 只读预检 → 重置旧运行 → `POST /api/start`。
  校验失败会保留当前运行。旧版纯阅读 Markdown 没有完整机读数据，需重新导出或使用同版 JSON。

页面只是展示层；`/api/start-from-run` 是代理自己的聚合接口，不改变两个上游的契约。
左栏：九个阶段（状态点 + 时长/条目/待办）  观测：质量门禁 / 事件回放（运行对比=后续）
主区：流程 | 依赖图 | 看板     顶部：实时 / 回放（只读） + 质量门禁徽标
右栏：检查器（无选中→运行概览；选中任务→溯源/内容/产物与证据/决策/事件/操作；选中阶段→判据/操作/事件）
底栏：后端与两个上游 · 存储 · 计划与版本 · 阶段 · 规格 · 质量门禁 · 同步时间（回放时显示 seq 位置）
```

- **九阶段**：讨论 / 需求快照 / 方案草案 / 评审整合 / 设计规格 → 任务计划 / 依赖编排 / 执行 / 交付确认。
  前五阶段的判据来自需求模块（`snapshot` / `drafts` / `reviews` / `spec`），后四阶段来自事件与快照；
  规格状态以 `Progress.spec` 为准（编排器按当前 spec.json 装配），阶段导航优先读 `Progress.phase`。
- **依赖图**：按 `layers` 分列（层头「第 N 层 · 并行 k」）；`force` 实线 / `data` 虚线 / `resource` 点线且不参与分层；
  节点带状态色、角色、`code/test/review` 类型、`M-xx`、估时、产物圆点；关键路径按估时取最长路径；缩放 <60% 隐藏次要信息。
  默认会显示计划自动生成的测试任务 `T{n}T`（kind=test）与评审任务 `T{n}R`（kind=review）。
- **看板**：进度 / 人工介入 / 成本（未提供，等 `/api/metrics`）/ 质量四张卡；阶段相关区块：
  讨论时间线、角色主张、共识/分歧矩阵、异议与未决、人工问答（A/B/C + 理由）、
  需求快照（可改单条文本）、设计规格与审查、计划审批与评审问题、执行证据（三态）、交付看板、运行总结。
- **检查器操作**：按对象状态给按钮（表 9 矩阵），禁用时给原因；写操作先确认，退回/跳过/终止必填理由。

## 四、契约对齐（v2.1 增补，逐条落到代码）

| 契约（contracts/README 第 16–23 条） | 页面实现 |
| --- | --- |
| 共识/分歧矩阵直接消费 `consensus_matrix` | `consensusMatrix()` 取 `result.consensus_matrix` → `/api/run` 的 `consensus_matrix` → `discussion.consensus_matrix`，渲染 `cells[].role_name/stance/reason/condition` 与 `support[]`，**不再自己从 board 算矩阵** |
| `PATCH /api/spec/item` 乐观锁 | 请求带 `expected_version` / `expected_hash`（来自 `snapshot.version/hash`）；响应按平铺字段更新；错误码 `STALE_VERSION` / `NOT_EDITABLE` / `UNKNOWN_RUN` / `INVALID_TEXT` 逐条提示 |
| `POST /api/graph/edit` 错误码与操作 | 本地先校验 `GRAPH_CYCLE` / `GRAPH_DANGLING` / `GRAPH_SELF_DEP` / `GRAPH_EDGE_EXISTS`（details.from/to）/ `GRAPH_TASK_STARTED` / `INVALID_OP`；操作支持 `add_edge` / `del_edge` / `set_edge_type`；成功按响应更新 `plan.version` 与 `edges`，`PLAN_VERSION_STALE` 提示刷新 |
| 交付三态 | `evidenceState()`：无证据 → `unverified`；最新一条 `exit_code≠0` → `failed`；`command=manual` 或 `codegen…`（前缀匹配，含 `codegen:<model>`）→ `unverified`（生成不等于验证，即使 `exit_code=-1` 也不判 failed）；其余真跑且 0 → `passed`。看板优先用后端 `delivery.items[].acceptance` |
| 回放 / 总结 | `GET /api/replay?seq=N`：整页切只读、暂停轮询、黄条「回放中」；`400 SEQ_OUT_OF_RANGE` 友好提示；`GET /api/summary` 的 `409 NOT_TERMINAL` 显示「未到终态」而不是报错；`summary.coverage` 兼容对象与字符串 `"not_applicable"` 两种形态 |
| `Progress.mode` / `phase` / `plan_review` | mode 徽标读 `Progress.mode`；阶段导航优先 `Progress.phase`；计划评审面板展开 `plan_review.issues`（code / task_id / message） |
| 计划审批带计划引用 | 批准/退回计划都带 `plan_id` + `plan_version`；退回规格带 `return_to=spec`，按钮按 `Progress.can_return_spec` 禁用并给原因 |

## 五、七个操作入口（本周验收范围）

| 操作 | 接口 | 页面位置 |
| --- | --- | --- |
| 读讨论、规格与共识矩阵 | `GET /api/job` + `GET /api/run` | 左栏前五阶段 + 看板作业 1 区块 |
| 改需求（单条文本，升版重审） | `PATCH /api/spec/item` | 需求快照表 → 改文本（理由必填） |
| 回答人工问题 A/B/C + 理由 | `POST /api/spec/answer` | 看板「人工问答」 |
| 计划审批 / 退回 / 交付确认与驳回 | `POST /api/events`（`human_op`） | 计划审批面板、交付看板、检查器操作 |
| 依赖图加边 / 删边 / 改类型 | `POST /api/graph/edit` | 依赖图「编辑」→ 加边 / 删边 / 改类型 |
| 单任务暂停 / 恢复 | `POST /api/events`（`human_op` + `pause/resume`） | 检查器（running / pending 任务） |
| 按 seq 只读回放 + 终态总结 + 证据 | `GET /api/replay`、`GET /api/summary` | 顶栏「回放（只读）」、交付阶段「运行总结」、执行「证据」 |

规格批准走需求模块的 `POST /api/spec/confirm`（规格门禁在需求侧），批准后才能生成计划。

## 六、缺字段一律「未提供」，不推断

后端没给的字段（当前：`Progress.storage`、`Progress.analysis` 之外的指标、`/api/metrics`）在页面上显示灰色
「未提供」徽标或明确提示，不猜值、不补默认值。字段一通即按契约渲染，页面不需要改代码。

## 七、端到端联调（真实上游，不只用替身）

```bash
# 先在需求工作台生成一次 spec 运行（记得 discuss=true 才有讨论数据）
# 再跑脚本，它会自己走：规格确认 → 导出手工规格 → 编排器建图 → 计划批准
#   → 图编辑（加边/改类型/删边/重复边/成环）→ 暂停恢复 → 任务完成
#   → 交付三态与确认 → 回放 → 总结 → 代理层
python modules/visualization/e2e_member5.py \
    --job <job_id> --run <运行目录名> \
    --req http://127.0.0.1:8011 --orch http://127.0.0.1:8012 --proxy http://127.0.0.1:8080
```

最近一次真实跑分（2026-12-01，mock 编排器 + mock 规格）：

```
OK  200  1 GET /api/job            OK  200  7a graph/edit add T1→T2T（plan v2）
OK  409  2 spec/answer（已回答过）  OK  409  7b 重复加边 → GRAPH_EDGE_EXISTS
OK  200  3 spec/confirm v3         OK  200  7c set_edge_type（v3）
OK  200  5 /api/start 12 任务      OK  200  7d del_edge（v4）
OK  409  7e 反向成环 → GRAPH_CYCLE OK  202  8 计划批准（带 plan_id/plan_version）
OK  202  9a pause T1               OK  202  9b resume T1
OK  202  11 交付确认               OK  200  12a replay?seq=5
OK  400  12b seq 越界              OK  200  12c summary（coverage 为对象）
OK  200  13 代理 /api/progress     OK  200  14 代理 /api/job
```

证据：mock 执行器不真跑命令，交付三态全为 `unverified`（契约第 17/22 条，生成不等于验证），
这是正确行为，不是缺数据。

## 八、自查

```bash
# 两套回归都要绿（注意要把 Python 与 Node 放到 PATH，否则真跑命令的用例会因 9009 失败）
python -m unittest discover -s tests
cd modules/requirements && python -m unittest discover -s tests
node --check modules/visualization/web/app.js
```

`tests/test_visualization.py` 里 `PageAnchorTest` 守旧页面（保留只读、不破坏既有回归），
`WorkbenchPageTest` 守新页面：三栏锚点、九阶段、consensus_matrix、乐观锁、图编辑错误码、
三态与 coverage 两形态、回放只读、代理路由。
