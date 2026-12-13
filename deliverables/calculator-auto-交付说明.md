# 成员 3：自动装配计算器工程交付说明（验收 B 候选）

> 交付对象：成员 6（干净空目录独立抽查）、成员 1（最终签收）
> 运行标识：`RUN-CALC-AUTO-001`
> 工程尝试：`G1-A1` / 功能测试：`FC-A1` / T-ACC 门禁：`TACC-V2-A1`（policy v2，passed）
> 生成日期：2026-12-13
> 生成方式：`modules/orchestrator/python/build_project.py` 一键总装（阶段 1 骨架 →
> 阶段 2 编码+配对单测 → 阶段 3 装配 → 自检 → 收口），**不是手工拼装**。

## 一、交付位置

| 内容 | 路径 | 摘要 |
| --- | --- | --- |
| 工程目录 | `deliverables/calculator-auto` | `manifest.json` SHA-256：`a27223fa012606292e897ce68104a94ee723ad10a69a275558350dc68899fc92` |
| 构建证据 | `deliverables/calculator-auto-evidence` | 阶段日志、测试输出、自检、返修记录 |
| 功能验收 | `deliverables/calculator-auto-evidence/functional/FC-A1` | 11/11 步通过 |
| G1 证据 | `deliverables/calculator-auto-evidence/g1` | `status=passed`（docker 按既有口径 `not_verified`）|
| T-ACC 门禁 | `deliverables/calculator-auto-evidence/tacc/TACC-V2-A1/acceptance_report.json` | `status=passed / exit=0`，8 项检查全 passed |
| T-ACC 基线 | `deliverables/calculator-auto-evidence/tacc/BASELINE.json` | `BASELINE-bd83c304eddd109b`（演练审批人；正式验收需成员 6 重新冻结）|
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
- 定向返修：正式产物 0 次（首次全绿）；单模块与集成级各有独立演练（见下）。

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

### 4. T-ACC：policy v2 完整门禁通过

```text
attempt: TACC-V2-A1
status : passed
exit   : 0
checks : functional_check / g1_engineering / anti_shell / entry_behavior /
         integrity / case_execution / coverage / baseline 全部 passed
coverage: ACC 6/6，场景 18/18，33/33 用例执行
policy : POLICY-IDEAFLOW-TACC v2（sha256 c8496f37…）
```

报告：`deliverables/calculator-auto-evidence/tacc/TACC-V2-A1/acceptance_report.json`；
逐条用例证据：同目录 `acceptance_cases.json`。

> 说明：本次门禁使用的 `BASELINE.json` 由成员 3 以 `human:member3-rehearsal` 演练身份冻结。
> 正式签收要求成员 6 用 `scripts/freeze_baseline.py --approved-by human:member6` 在工程外
> 重新冻结基线，再由成员 4 在空目录重建并复跑；本报告证明产物本身可通过完整门禁。

### 5. 两级返修闭环证据

- 单模块：`deliverables/calculator-auto-evidence/repair-drill/`
  （25 用例 4F+3E → 1 轮修复 → 25 用例 OK，`tests/` 哈希不变）；
- 集成级（T-ACC 报告驱动）：`deliverables/calculator-auto-evidence/tacc-repair-drill/`
  （真实集成失败 7 条 → 结构化失败报告 → 1 轮白名单修复 → 自检 OK → **重跑完整 T-ACC passed**）。

## 四、来源与装配口径

| 项 | 内容 |
| --- | --- |
| 规格 | `cases/specs/calculator.spec.json`（`SPEC-CALC-AUTO-001`，v1，6 条 ACC）|
| 产品画像 | `cases/specs/calculator.app.json`（CLI 绑定、使用示例、单测样例、用户剧本）|
| 模型回复 | `cases/specs/calculator.transcript.json` + `cases/specs/replies/calculator/*.py`（离线回放 provider；本机无模型凭据）|
| 骨架 | `scaffold_contract.json`，`SCF-CALC-AUTO-001`，revision 1 |
| 清单 | `app_manifest.json`，`MAN-CALC-AUTO-001`，stage verified |
| 考纲 | `docs/testing_policy.json` v2（sha256 `c8496f377706ed322f075211736b0d8554580102041a2a20b798e10820155c83`）|
| 基线 | `TACC-V2-A1` 使用 `BASELINE-bd83c304eddd109b`（演练）；正式验收由成员 6 重新冻结 |
| provider 调用 | `codegen:MOD-M-01`、`codegen:MOD-M-02`、`codegen:MOD-M-03` |
| 时间 | 2026-12-13（UTC 13:43 构建完成）|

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
| 验收 | 6 CLI + 400 题 + G1/G2 | 同上 + 工程自带测试 + T-ACC v2 完整门禁 passed |

## 六、已知边界

- T-ACC 报告使用成员 3 演练基线；正式验收需成员 6 重新冻结基线、成员 4 空目录重建复跑、
  成员 1 签收；
- 本机无模型凭据，业务源码为离线回放录制结果；工作台真实模型体验仍未完成；
- 只覆盖 CLI 形态；`web/gui` 需要 `ui_structure` 与 HTTP 探活，契约已预留；
- 400 题批检使用仓库既有生成器 `eval/arith_check.py`（seed `20261130`），与手工基准同口径；
- `docker` 检查按既有口径 `not_verified`，不影响 CLI 交付。
