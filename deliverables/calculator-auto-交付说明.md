# 成员 3：自动装配计算器工程交付说明（验收 B 候选）

> 交付对象：成员 6（干净空目录独立抽查）、成员 1（最终签收）
> 运行标识：`RUN-CALC-AUTO-001`
> 工程尝试：`G1-A1` / 功能测试：`FC-A1` / T-ACC 用例执行：`TACC-CASES-A1`
> 生成日期：2026-12-11
> 生成方式：`modules/orchestrator/python/build_project.py` 一键总装（阶段 1 骨架 →
> 阶段 2 编码+配对单测 → 阶段 3 装配 → 自检 → 收口），**不是手工拼装**。

## 一、交付位置

| 内容 | 路径 | 摘要 |
| --- | --- | --- |
| 工程目录 | `deliverables/calculator-auto` | `manifest.json` SHA-256：`2270769ef12f7171ddeb3d85592495056bc4897ea963467c14cbdbde5906a819` |
| 构建证据 | `deliverables/calculator-auto-evidence` | 阶段日志、测试输出、自检、返修记录 |
| 功能验收 | `deliverables/calculator-auto-evidence/functional/FC-A1` | 11/11 步通过 |
| G1 证据 | `deliverables/calculator-auto-evidence/g1` | `status=passed`（docker 按既有口径 `not_verified`）|
| T-ACC 用例执行 | `deliverables/calculator-auto-evidence/tacc/TACC-CASES-A1/acceptance_report.json` | 33/33 用例、ACC 6/6、基线一致；`t_acc_complete=NOT_IMPLEMENTED`（退出码 3）|
| T-ACC 基线（演练） | `deliverables/calculator-auto-evidence/tacc/BASELINE.json` | 成员 3 演练基线，正式验收需成员 6 重新冻结 |
| 来源规格/画像/回放 | `deliverables/calculator-auto-evidence/source` | `spec.json` / `profile.json` / `transcript.json` |

工程文件（16 个，全部由流水线落盘）：

```text
calculator-auto/
├── main.py                     # 入口：真实 import 并调用 3 个上游模块（AST 防套壳通过）
├── README.md                   # 外部用户说明书（由 app_manifest 渲染）
├── scaffold_contract.json      # 阶段 1 骨架契约（revision 1）
├── app_manifest.json           # 成品清单（stage=verified）
├── manifest.json               # G1 逐文件哈希清单
├── requirements.txt / requirements.lock   # 无第三方依赖
├── src/calccore/
│   ├── __init__.py
│   ├── parser.py               # tokenize(expression)：词法分析（MOD-M-01）
│   ├── ops.py                  # evaluate(expression)：递归下降求值（MOD-M-02，import parser）
│   └── formatting.py           # format_result(value)：结果格式化（MOD-M-03）
└── tests/
    ├── __init__.py
    ├── test_parser.py          # 3 条配对单测（normal/boundary/error）
    ├── test_ops.py             # 11 条配对单测
    ├── test_formatting.py      # 7 条配对单测
    ├── test_integration.py     # 4 条跨模块集成测试
    └── t_acc_cases.json        # ACC-01..06 → 33 条可执行用例映射（25 unit + 8 CLI external）
```

## 二、启动方式（干净空目录）

把 `calculator-auto/` 复制到一个空目录，只按 README 操作：

```bash
python main.py "3 + 4"        # 7
python main.py "-2.5 * 4"     # -10
python main.py "7 / 2"        # 3.5000
python main.py "1 / 3"        # 0.3333
python main.py "1 + 2 * 3"    # 7（先乘除后加减）
python main.py "(1 + 2) * 3"  # 9（括号优先）
python main.py "1 / 0"        # stderr: error: division by zero，退出码 1
python main.py "2 +"          # stderr: error: invalid expression，退出码 1
```

工程自带测试（零依赖标准库）：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

干净空目录抽查（2026-12-11 本地复跑）：把 `calculator-auto/` 复制到全新空目录，
只按 README 操作，6 条 CLI 输出符合预期，`eval/arith_check.py --count 400 --seed 20261130`
输出 `400/400 passed`，工程自带 25 个用例全绿。

## 三、验收结果

### 1. 自动装配自检（成员 3 侧，不替代 T-ACC）

```text
stage1_scaffold  passed   modules=3 entry=main.py
stage2_encode    passed   modules=3 cases=33（ACC→用例映射条目）
stage3_assemble  passed   entry=main.py
self_check       passed   单元/集成/探活全部通过
finalize_manifest passed  stage=verified
```

- 单测：25 个用例全绿（21 个模块单测 + 4 个集成测试，`unit_command` 通配收集）；
- 集成测试：4 个用例全绿（入口 AST 防套壳、上游模块可导入、全部使用示例、子进程黑盒）；
- 探活：`python main.py "3 + 4"` → `7`，退出码 0；
- 定向返修：正式产物 0 次（首次全绿）；另有**故意注入错误模块**的返修闭环演练
  （失败取证 → 单模块返修 → 复跑通过），证据在
  `deliverables/calculator-auto-evidence/repair-drill/`；
- T-ACC 报告驱动的集成返修演练（失败报告 → 白名单返修 → 重跑 T-ACC），证据在
  `deliverables/calculator-auto-evidence/tacc-repair-drill/`。

### 2. 功能验收：6 条 CLI + 400 题 + 有限值 + 工程自带测试

```text
attempt: FC-A1
status: passed（11/11 步）
```

| 场景 | 输入 | 实际 |
| --- | --- | --- |
| 整数 | `3 + 4` | `7`，退出码 0 |
| 负数与小数 | `-2.5 * 4` | `-10`，退出码 0 |
| 实数除法 | `7 / 2` | `3.5000`，退出码 0 |
| 实数除法 | `1 / 3` | `0.3333`，退出码 0 |
| 优先级 | `1 + 2 * 3` | `7`，退出码 0 |
| 括号 | `(1 + 2) * 3` | `9`，退出码 0 |
| 除零 | `1 / 0` | stderr `error: division by zero`，退出码 1 |
| 非法输入 | `2 +` | stderr `error: invalid expression`，退出码 1 |

```text
batch-400 : 400/400 passed
finite-400: 400 个结果全部有限
project-tests: 工程自带 25 个用例全绿
```

报告：`deliverables/calculator-auto-evidence/functional/FC-A1/functional_report.json`

### 3. G1：装配后的工程

```text
attempt: G1-A1
status : passed
```

关键检查：manifest 可读且逐文件哈希/大小一致；Python 版本声明一致；全新 venv + `pip check`；
项目模块可导入；CLI 冒烟与重复执行通过。`docker` 为既有 P1 可选项，`not_verified`。

报告：`deliverables/calculator-auto-evidence/g1/report.json`

### 4. T-ACC：用例执行 / 覆盖 / 基线已通过，裁判收口待成员 6

```text
attempt: TACC-CASES-A1（--cases tests/t_acc_cases.json --baseline .../BASELINE.json）
status : error
exit   : 3
case_execution : passed  33/33 用例通过
coverage       : passed  ACC 6/6，场景 18/18（missing_scenarios=[]）
baseline       : passed  基线一致
t_acc_complete : error   NOT_IMPLEMENTED（G1 / AST / functional_check 尚未接入）
```

`scripts/run_t_acc.py` 已用本工程自己的 `tests/t_acc_cases.json` 真实执行 33 条用例
（25 条 unit + 8 条 CLI external），每条 ACC 的 normal/boundary/error 均有独立测试覆盖，
并通过测试基线冻结检查。当前退出码 3 的唯一原因是成员 6 的
`t_acc_complete` 检查器仍固定返回 `NOT_IMPLEMENTED`（G1/AST/functional_check 未接入）；
**这不是产物失败，也不能当作 A 级验收通过**。成员 6 接入后，用同一命令即可得到最终结论。

报告：`deliverables/calculator-auto-evidence/tacc/TACC-CASES-A1/acceptance_report.json`

## 四、来源与装配口径

| 项 | 内容 |
| --- | --- |
| 规格 | `cases/specs/calculator.spec.json`（`SPEC-CALC-AUTO-001`，v1，6 条 ACC）|
| 产品画像 | `cases/specs/calculator.app.json`（CLI 绑定、使用示例、单测样例、用户剧本）|
| 模型回复 | `cases/specs/calculator.transcript.json` + `cases/specs/replies/calculator/*.py`（离线回放 provider；本机无模型凭据）|
| 骨架 | `scaffold_contract.json`，`SCF-CALC-AUTO-001`，revision 1 |
| 清单 | `app_manifest.json`，`MAN-CALC-AUTO-001`，stage verified |
| 考纲 | `docs/testing_policy.json` v1（SHA-256 见 `tacc/TACC-CASES-A1/acceptance_report.json` 的 `policy_ref`）|
| provider 调用 | `codegen:MOD-M-01`、`codegen:MOD-M-02`、`codegen:MOD-M-03` |
| 时间 | 2026-12-11（UTC 09:25 构建完成）|

业务源码来自“录下来的模型回复”，但**装配环节全部由流水线生成**：骨架契约、配对单测、
ACC 映射、主入口、集成测试、README、两份清单、G1 清单。换成 `--provider live` 并配置
`.env` 后，同一套代码走真实模型，装配逻辑不变。

## 五、与手工基准（`deliverables/calculator`）的区别

| 维度 | 手工基准 | 本次自动装配 |
| --- | --- | --- |
| 模块 | 单文件 + 1 个辅助模块 | 3 个兄弟模块，`ops` 真实 import `parser` |
| 表达式 | 只支持单个二元运算 | 递归下降，支持优先级与括号 |
| 测试 | 无工程内测试 | 21 条配对单测 + 4 条跨模块集成测试 |
| 入口 | 手写 | 由产品画像绑定生成，AST 防套壳检查通过 |
| 契约 | 无 | `scaffold_contract.json` + `app_manifest.json` + `t_acc_cases.json` |
| 验收 | 6 CLI + 400 题 + G1/G2 | 同上 + 工程自带测试 + T-ACC 用例/覆盖/基线（收口待成员 6）|

## 六、已知边界

- T-ACC 的 `t_acc_complete`（G1/AST/functional_check）仍由成员 6 实现中，本轮已通过其
  用例执行（33/33）、ACC 覆盖（6/6、18/18）与测试基线检查；退出码 3 不代表产物失败；
- 提交的 `BASELINE.json` 审批人是 `human:member3-rehearsal`，仅用于演练；
  正式验收必须由成员 6 重新冻结（`tacc_baseline.py --approved-by human:member6`）；
- 本机无模型凭据，业务源码为离线回放录制结果；真实模型路径需 `.env`；
- 只覆盖 CLI 形态；`web/gui` 需要 `ui_structure` 与 HTTP 探活，契约已预留；
- 400 题批检使用仓库既有生成器 `eval/arith_check.py`（seed `20261130`），与手工基准同口径；
- `docker` 检查按既有口径 `not_verified`，不影响 CLI 交付。
