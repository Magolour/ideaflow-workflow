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
├── demo_upstreams.py     # 双上游替身：接口没通时也能走查（字段按真实契约）
└── progress_fixture.py   # 早前的 Progress 契约夹具（保留，给成员 6 做断言用）
```

## 一、怎么跑

```bash
# 1) 真上游（两个进程，端口按团队默认）
python modules/orchestrator/python/agent.py serve --port 8000 --out output/demo --mock
python -m ideaflow.server --port 8001          # 需求模块（在 modules/requirements 下）

# 2) 聚合服务：页面与两个上游同源
python modules/visualization/server.py --port 8080 \
    --orchestrator http://127.0.0.1:8000 \
    --requirements http://127.0.0.1:8001

# 浏览器打开 http://127.0.0.1:8080/?job=<需求模块 job_id>
```

接口还没通时用替身（**联调/走查专用，不进交付链路**）：

```bash
python modules/visualization/demo_upstreams.py --orchestrator 8100 --requirements 8101
python modules/visualization/server.py --port 8080 \
    --orchestrator http://127.0.0.1:8100 --requirements http://127.0.0.1:8101
# http://127.0.0.1:8080/?job=JOB-20261126-01
```

## 二、代理路由（server.py）

| 上游 | 路径 |
| --- | --- |
| 需求模块（成员 2） | `GET /api/job`、`GET /api/job/events`、`PATCH /api/spec/item`、`POST /api/spec/answer`、`POST /api/spec/confirm`、`POST /api/clarify`、`POST /api/generate`、`GET/POST/DELETE /api/run(s)`、`GET /api/download`、`GET /api/case`、`POST /api/llm/test` |
| 编排器（成员 1/3/4） | `GET /api/progress`、`POST /api/start`、`POST /api/import`、`POST /api/events`、`POST /api/graph/edit`、`GET /api/replay`、`GET /api/summary`、`GET /api/health` |
| 本服务 | `GET /api/agg/health`（一次问两个上游，供顶栏与状态栏） |

上游不在线返回 `502 {error:"UPSTREAM_UNAVAILABLE", message, details:{upstream,path}}`，
页面显示「需求模块不可用 / 编排器不可用」并给重试，不伪装成空数据。上游的错误体原样透传。

## 三、页面结构（文档 3.5 / 4.x）

```
顶栏：项目/运行切换 · mode 徽标 · 健康与同步 · 导出报告 · 新建运行
左栏：九个阶段（状态点 + 时长/条目/待办）  观测：质量门禁 / 事件回放（运行对比=后续）
主区：流程 | 依赖图 | 看板     顶部：实时 / 回放（只读） + 质量门禁徽标
右栏：检查器（无选中→运行概览；选中任务→溯源/内容/产物与证据/决策/事件/操作；选中阶段→判据/操作/事件）
底栏：后端与两个上游 · 存储 · 计划与版本 · 规格 · 质量门禁 · 同步时间（回放时显示 seq 位置）
```

- **九阶段**：讨论 / 需求快照 / 方案草案 / 评审整合 / 设计规格（取 `/api/job`）→ 任务计划 / 依赖编排 / 执行 / 交付确认（取 `/api/progress`）。
  前五阶段状态由需求模块的 `result` 判定（snapshot / drafts / reviews / spec），后四阶段由事件与快照判定，**导航不猜状态**（文档 3.4）。
- **依赖图**：按 `layers` 分列（层头「第 N 层 · 并行 k」）；`force` 实线 / `data` 虚线 / `resource` 点线且不参与分层；
  节点带状态色、角色、`M-xx`、估时、粒度偏粗（>3 天）、产物圆点；关键路径按估时取最长路径；缩放 <60% 隐藏次要信息。
- **看板**：进度 / 人工介入 / 成本（未提供，等 `/api/metrics`）/ 质量四张卡；阶段相关区块：
  讨论时间线、角色主张、共识矩阵（四态 + 共识判定）、异议与未决、人工问答（A/B/C + 理由）、
  需求快照（可改单条文本）、设计规格与审查、任务计划与评审问题、执行证据（三态）、交付看板。
- **检查器操作**：按对象状态给按钮（表 9 矩阵），禁用时给原因；写操作先确认，退回/跳过/终止必填理由。

## 四、七个操作入口（本周范围）

| 操作 | 接口 | 页面位置 |
| --- | --- | --- |
| 读讨论与规格 | `GET /api/job?id=` | 左栏前五阶段 + 看板作业 1 区块 |
| 改需求（单条文本） | `PATCH /api/spec/item` | 需求快照表 → 改文本（理由必填） |
| 回答人工问题 | `POST /api/spec/answer` | 看板「人工问答」A/B/C + 理由 |
| 审批 / 退回 / 交付确认 | `POST /api/events`（`human_op`） | 检查器操作、交付看板 |
| 图编辑（加边 / 删边） | `POST /api/graph/edit` | 依赖图「编辑」→ 点两点加边 / 点边删除 |
| 暂停 / 恢复 | `POST /api/events`（`human_op` + `pause/resume`） | 检查器（running / blocked 任务） |
| 回放 / 总结 | `GET /api/replay?seq=N`、`GET /api/summary` | 顶栏「回放（只读）」、终态总结 |

规格批准走需求模块的 `POST /api/spec/confirm`（规格门禁在需求侧），批准后才允许生成计划。

## 五、缺字段一律「未提供」，不推断

后端没给的字段（当前：`Progress.mode`、`plan_review`、`task.kind/evidence/started_at`、
`delivery`、`decisions`、`/api/graph/edit`、`/api/replay`、`/api/summary`）在页面上显示灰色
「未提供」徽标或明确提示，不猜值、不补默认值。字段一通即按契约渲染，页面不需要改代码。

## 六、图编辑的本地校验（文档 5.4）

前端先用已加载的 `edges`/`tasks` 做检查，能立刻拒绝的不发请求；服务端再用 `validate_edges + topo_layers` 复校。

| 错误码 | 本地触发条件 |
| --- | --- |
| `GRAPH_DANGLING` | 端点不在当前任务集合 / 删除不存在的边 |
| `GRAPH_SELF_DEP` | `from == to` |
| `GRAPH_DUP_ID` | 同一方向已有边 |
| `GRAPH_TASK_STARTED` | 改动或删除已开始（非 pending）任务 |
| `GRAPH_CYCLE` | 加入后按非 resource 边 DFS 检出环，报出环路径 |

成功后按文档 6.7：计划版本 +1、重新进入 `waiting_human(plan_approval)`、写 `plan_edited` 与 `graph_validated`。

## 七、回放（文档 5.2 / 4.7）

进入回放整页切只读：顶部「回放中 · 返回实时」、主区黄条纹、所有操作按钮禁用、底部显示
「回放位置 seq N / M」。回放与实时**不混用**：`viewState()` 是唯一取数口，回放时全部展示取
`/api/replay` 的 `state/edges`，退出回放恢复增量。深链 `/#replay=9` 可直接复现某次回放位置。

## 八、当前缺口（等成员 3/4，接口一通页面即生效）

- `POST /api/graph/edit`（成员 4）：本地校验与交互已就绪，提交时会因 404 提示「接口未就绪」。
- `GET /api/replay` / `GET /api/summary`（成员 3）：回放与总结卡按契约实现，接口未上线时给出明确提示。
- `TaskState.evidence` / `artifact_ids`（成员 3）、`Progress.delivery`（成员 1/4）：交付三态在有数据时按
  「任一 exit≠0 → failed；全 0 → passed；无证据 → unverified」判定，无数据一律 unverified。
- `Progress.plan_review`（成员 4 已交付的部分）：面板已能展开 issues 与任务号。
- 退回「规格 / 计划」入口等成员 1 定义；`/api/spec/*` 的 `run_id` 以需求模块为准（job → result.run_id）。

## 九、自查

```bash
python -m py_compile modules/visualization/server.py modules/visualization/demo_upstreams.py
node --check modules/visualization/web/app.js
python -m unittest discover -s tests          # 不新增根目录测试，避免占成员 6 的地盘
```
