# 五步演示脚本（课堂作业 3）

- 版本：v1（2026-11-26）
- 用途：整组验收与答辩现场，一条干净的运行从头跑到尾
- 前置：本机 Python 可用，`pytest` 可跑；端口 8071 未被占用

## 0. 准备一次干净运行

```bash
cd "D:/软件工程/第二次课堂作业/ideaflow-workflow"
rm -rf output/demo5
python modules/orchestrator/python/agent.py serve --mock --port 8071 --out output/demo5
```

另开一个终端放公共函数：

```bash
cd "D:/软件工程/第二次课堂作业/ideaflow-workflow"
python - <<'PY'
import json, urllib.request, urllib.error
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 绕过系统代理
B = "http://127.0.0.1:8071"

def get(path):
    return json.load(o.open(B + path))

def post(path, data):
    req = urllib.request.Request(B + path, data=json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        return json.load(o.open(req)), 200
    except urllib.error.HTTPError as exc:
        return json.load(exc), exc.code

spec = json.load(open("contracts/examples/spec.normal.json", encoding="utf-8"))
body, code = post("/api/start", spec)
print(code, body["progress"]["status"], body["progress"]["plan_id"], body["progress"]["plan_version"])
PY
```

期望：`200 waiting_human PLAN-SPEC-001 1`

---

## 第 1 步：改一条需求，规格升版（成员 2）

> 依赖：T-07 / T-08（需求工作台）。本步在需求工作台页面上操作，不在编排器页面。

1. 起需求工作台：`cd modules/requirements && python -m ideaflow.server --port 8073 --out output/demo5/requirements`
2. 打开 `http://127.0.0.1:8073/`，选一次运行，在「需求快照」页签把一条 R 条目改两三个字并保存；
3. 观察：

| 检查点 | 期望 |
| --- | --- |
| 规格版本 | 比修改前 +1 |
| 审计 | 自动重跑，页面显示新的 `counts` |
| 旧版本 | `spec.v{旧版本}.json`、`audit.v{旧版本}.json` 仍在 |
| 事件 | 出现 `requirement_revised` 与 `spec_reaudited` |

失败样例（可选）：把条目文本改成空，应返回 `INVALID_TEXT`，版本不变。

---

## 第 2 步：图编辑与计划评审（成员 5 演示，成员 1 补充）

> 依赖：T-05 / T-06（图编辑）、T-12（计划评审可见）。D3 前接口返回 404 属预期。

```bash
# 2.1 加一条边（合法）
python - <<'PY'
import json, urllib.request, urllib.error
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
B = "http://127.0.0.1:8071"
p = json.load(o.open(B + "/api/progress"))
body, code = None, None
req = urllib.request.Request(B + "/api/graph/edit",
    data=json.dumps({"plan_id": p["plan_id"], "plan_version": p["plan_version"],
                     "ops": [{"op": "add_edge", "from": "T1", "to": "T2", "type": "force"}],
                     "actor": "demo", "reason": "演示加边"}).encode(),
    headers={"Content-Type": "application/json"})
try:
    body = json.load(o.open(req)); code = 200
except urllib.error.HTTPError as exc:
    body = json.load(exc); code = exc.code
print(code, body)
PY
```

| 检查点 | 期望 |
| --- | --- |
| 合法加边 | 200，`plan.version` +1，进度回到 `waiting_human`（`gate_type=plan_approval`） |
| 事件 | 新增 `plan_edited`、`graph_validated` |

```bash
# 2.2 故意成环（非法）
# 把上面的 from/to 换成 {"from": "T3", "to": "T1"}，重跑
```

| 检查点 | 期望 |
| --- | --- |
| 成环 | 409，`error=GRAPH_CYCLE`，`details.cycle` 列出环节点 |
| 完整性 | 事件流没有新增事件，计划版本不变 |

2.3 展开审批面板：能看到计划评审问题（`plan_review.issues`），每条带 `code`、`task_id`、`message`。

本步造问题用两种方式，不要再用 `TASK_TOO_LARGE`——超限任务会被自动拆分消解：

| 造法 | 期望 code | 说明 |
| --- | --- | --- |
| 把模块估时改成 6 天以上 | `TASK_SPLIT`（major） | 写明原估时与拆后条数；拆出的任务验收项应与父任务不同 |
| 计划里引用规格中不存在的接口或模块 | `OUT_OF_SPEC_INTERFACE` / `OUT_OF_SPEC_DESIGN_REF`（blocking） | 面板显示阻断项；当前口径只告警，不阻断派发 |
| 缺测试任务（T-16 落地后） | `TEST_MISSING` | 可用手工构造计划注入 |

检查点：`plan_review.counts.total` 等于 `issues` 长度；每条 issue 的任务号能在 `tasks` 里找到。

---

## 第 3 步：真实执行证据与交付三态（成员 3）

> 依赖：T-02（执行器与证据）、T-19（编码执行器）、T-16（生成测试任务）。
> 执行器未接入前，用人工参考实现 + 手写 `evidence.json` 验证接线；接入后按 3.3 的 300 题案例走真实链路。

```bash
# 3.1 批准计划，观察是否开始派发
python - <<'PY'
import json, urllib.request
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
B = "http://127.0.0.1:8071"
p = json.load(o.open(B + "/api/progress"))
req = urllib.request.Request(B + "/api/events",
    data=json.dumps({"type": "human_op", "action": "approve", "operator": "demo",
                     "plan_id": p["plan_id"], "plan_version": p["plan_version"]}).encode(),
    headers={"Content-Type": "application/json"})
o.open(req)
print("approved")
PY
```

| 检查点 | 期望 |
| --- | --- |
| 计划包含测试任务 | `tasks[].kind` 里同时出现 `code` 与 `test`，测试任务 `depends_on` 指向编码任务 |
| 证据字段 | 任务完成后 `tasks[].evidence` 非空，含 `artifact_id`、`exit_code`、`duration_ms` |
| 交付三态 | 任一 `exit_code != 0` → `failed`；真跑过命令且全 0 → `passed`；`manual` / `codegen:*` 证据或无证据 → `unverified` |

3.2 造一个失败任务：把测试命令改成必然失败（例如 `python -c "raise SystemExit(2)"`），重跑该任务，交付清单应显示 `failed` 且能展开看到退出码 2。

### 3.3 300 题案例：从需求到经过测试的产品（T-19）

案例资产已就绪，执行器接入后按这条走真实链路：

| 资产 | 路径 | 用途 |
| --- | --- | --- |
| **演示规格** | `eval/cases/arith_spec.json` | 入口 2 直接导入，已过规格门禁，测试任务自带 300 题命令 |
| 需求文案 | `eval/cases/arithmetic-300.md` | 入口 1 的输入，用于演示"从想法生成规格" |
| 校验脚本 | `eval/arith_check.py` | 生成 300 道题并校验，退出码 0/1 |
| 参考实现 | `eval/arith_ref.py` | 人工参考实现，生成失败时保底演示 |

```bash
# 单独验证校验脚本本身可用（不依赖平台）
python eval/arith_check.py --target eval/arith_ref.py --count 300
# 期望：300/300 passed，退出码 0
```

平台侧的推荐链路（入口 2，一条命令演示到底）：

1. 新建输出目录，把 `eval/arith_check.py` 复制进去（测试命令的 cwd 是输出目录）；
2. 启动服务 `--out <输出目录> --auto-exec`（建议加 `IDE_FLOW_LLM=0`，跳过模型规划、按规格确定性拆任务，
   否则模型会把单模块拆成多个任务并把工期摊薄），`POST /api/start` 提交 `eval/cases/arith_spec.json`；
3. 批准计划：`T1` 由编码执行器生成 `arith.py`，`T1T` 执行
   `python -B arith_check.py --target arith.py --count 300`；
4. `T1T` 的证据是 `passed`，`stdout_tail` 为 `300/300 passed`；`T1` 是 `unverified`（生成不等于验证）。

入口 1（需求文案）走的是另一条路：真模型要先跑讨论和规格（约 6 分钟），生成的规格本身不带
`cmd:`，所以测试任务只会做 `py_compile`，演示时不要把入口 1 说成"跑过了 300 题"。

| 检查点 | 期望 |
| --- | --- |
| 代码产出 | `write_paths` 内出现生成的文件，证据里有 `content_hash` 与行数 |
| 测试证据 | 测试任务 `exit_code=0`，`stdout_tail` 含 `300/300 passed` |
| 失败路径 | 故意把参考实现改成算错一道题，测试任务应变 `failed`，证据含非 0 退出码 |

2026-12-01 实测（T-19 已接入）：把上面三条验收写成任务验收项后，模型生成 107 行 `arith.py`，
证据 `command=codegen:deepseek-chat`、`exit_code=0`、`duration_ms=4115`，
`python eval/arith_check.py --target <生成文件> --count 300` 得到 `300/300 passed`、退出码 0。
另一条实测：验收项若写成"整数四则运算"，生成的实现会做整除，300 题只过 144/300；
验收项要写明"可含小数、除法按实数除、误差 1e-6 以内"，生成质量由任务验收项决定。

2026-12-01 补测（规格入口，完整链路）：把 `cmd: python -B arith_check.py --target arith.py --count 300`
写进规格模块的验收项后，计划里这条命令落在 `T1T`，code 任务保留实现描述。真实模型跑完整流程，
三个测试任务都是 `passed`（`stdout_tail` 分别是 `300/300 passed` 与 `checked 300 cases, 0 failures`），
code 任务仍是 `unverified`。交付清单能同时看到"生成完成"和"验证通过"两种状态。

> 注意：模型规划会改写验收文案（例如给命令尾巴加"全部通过"），所以测试命令只取规格原文；
> 规格没写命令时，测试任务默认对唯一的 `.py` 产物跑 `python -m py_compile`，只算语法检查。

---

## 第 4 步：暂停与恢复（成员 4）

> 依赖：T-04。D5 前未实现时，本步可略。

```bash
# 4.1 找一条 running 任务后暂停
python - <<'PY'
import json, urllib.request
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
B = "http://127.0.0.1:8071"
p = json.load(o.open(B + "/api/progress"))
running = [t["task_id"] for t in p["tasks"] if t["status"] == "running"]
print("running:", running)
if running:
    req = urllib.request.Request(B + "/api/events",
        data=json.dumps({"type": "human_op", "action": "pause",
                         "task_id": running[0], "operator": "demo"}).encode(),
        headers={"Content-Type": "application/json"})
    o.open(req)
    print("paused", running[0])
PY
```

| 检查点 | 期望 |
| --- | --- |
| 暂停 | 该任务不再被派发，`running` 数不变；事件 `task_paused` |
| 恢复 | 发 `action=resume` 后继续推进 |
| 范围 | 失败时错误码说明暂停范围（单任务还是整实例） |

---

## 第 5 步：回放与终态总结（成员 3）

> 依赖：T-09（回放）、T-10（总结）、T-11（展示）。

```bash
python - <<'PY'
import json, urllib.request, urllib.error
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
B = "http://127.0.0.1:8071"

# 5.1 回放到中途序号
for seq in (3, 5):
    try:
        r = json.load(o.open(f"{B}/api/replay?seq={seq}"))
        print(seq, r["state"]["status"], len(r["state"]["tasks"]))
    except urllib.error.HTTPError as exc:
        print(seq, exc.code, json.load(exc)["error"])

# 5.2 终态总结
try:
    s = json.load(o.open(B + "/api/summary"))
    print("summary:", s["duration"]["seconds"], s["rework"], s["coverage"])
except urllib.error.HTTPError as exc:
    print("summary", exc.code, json.load(exc)["error"])
PY
```

| 检查点 | 期望 |
| --- | --- |
| 回放 | 任意 `seq` 的状态与 `runtime_state.json` 重建结果一致；越界返回 `400 SEQ_OUT_OF_RANGE` |
| 总结 | 终态返回 `duration / gate_waits / rework / failures / coverage / open_items`；未终态返回 `409 NOT_TERMINAL` |
| 零分母 | 需求条数为 0 时 `coverage = "not_applicable"`，不判通过 |

---

## 截图清单（成员 5）

| 文件 | 画面 |
| --- | --- |
| `docs/screenshots/w11-01-plan-review.png` | 审批面板展开计划评审问题 |
| `docs/screenshots/w11-02-graph-error.png` | 成环被拒并指出任务 |
| `docs/screenshots/w11-03-evidence.png` | 检查器里的证据列表（命令与退出码） |
| `docs/screenshots/w11-04-delivery.png` | 交付三态（passed / failed / unverified） |
| `docs/screenshots/w11-05-summary.png` | 终态总结卡片 |

## 备注

- 每一步失败时先看 `GET /api/progress` 的 `last_error`，再看事件流最后三条；
- 演示前确认没有旧实例：重复 `POST /api/start` 会返回 409，需要换 `--out` 目录；
- 契约相关的口径以 `contracts/README.md` 第 16–18 条与设计文档 §6.10 为准。
