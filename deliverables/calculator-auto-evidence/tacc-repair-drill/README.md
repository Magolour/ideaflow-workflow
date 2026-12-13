# T-ACC 失败报告 → 集成级定向返修演练（阶段 C，policy v2）

> 目的：证明成员 3 的返修桥能读懂成员 6 的 `acceptance_report.json`，在独立演练副本里
> 把真实集成失败定向修好，并在返修后**重跑完整 T-ACC 门禁直至通过**（policy v2）。
> 演练副本与 `deliverables/calculator-auto` 最终产物完全隔离。

## 一、演练步骤

1. 用 `build_project.py` 在临时目录重新装配一份 calculator 工程，再复制成独立演练副本；
2. 注入可重复的真实失败：把 `src/calccore/ops.py` 的 `+` 实现改成减法；
3. 重写 G1 清单，按 `contracts/v2/acceptance-report.schema.json` 生成结构化失败报告
   （`00-failed-report.json`，`status=failed / exit_code=1`，`policy_ref` 按当前
   `docs/testing_policy.json` 动态读取 v2）；
4. 用 `tacc_repair.py` 执行返修（`--provider transcript`，回复里给出修好的 `ops.py`），
   每轮前后比对 `tests/` 哈希，修完重跑单测/集成/AST 自检；
5. 返修后**重跑完整 T-ACC**（`--rerun-tacc --cases tests/t_acc_cases.json --baseline BASELINE.json`）。

## 二、结果

```text
返修前：Ran 25 tests，FAILED (failures=4, errors=3)     -> 01-before-unit_tests.txt
返修轮次：1 轮，目标 MOD-M-02，tests_unchanged=True
返修后：Ran 25 tests，OK                               -> 03-after-unit_tests.txt
返修后 T-ACC：exit=0 / status=passed
  functional_check / g1_engineering / anti_shell / entry_behavior /
  integrity / case_execution(33/33) / coverage(6/6,18/18) / baseline 全部 passed
桥结论：passed —— 返修后完整门禁通过
```

桥梁证据：`02-report_bridge.json`（报告哈希、分类、目标、每轮前后哈希、测试基线、
自检结果、T-ACC 重跑摘要）；T-ACC 重跑报告：`04-rerun-acceptance_report.json`。

## 三、边界说明

- 失败报告按冻结 schema 构造（真实 T-ACC 对“修复前工程”会因失败返回 1，但本演练在
  独立副本里先注入失败再构造同结构报告，避免污染最终产物）；桥代码不依赖报告来源；
- `BASELINE.json` 的审批人是 `human:member3-rehearsal`，只用于离线演练；
  正式验收必须由成员 6 用 `scripts/freeze_baseline.py --approved-by human:member6` 重新冻结；
- 返修桥对 `NOT_IMPLEMENTED`、输入错误、哈希不匹配、覆盖/契约失败一律直接停止，
  不把基础设施问题送模型改业务代码（见 `tests/test_tacc_repair.py`）。

## 四、复跑

```powershell
# 失败报告 -> 返修 -> 自检 -> 重跑完整 T-ACC
py -3 modules/orchestrator/python/tacc_repair.py `
  --workspace <演练副本> --report <acceptance_report.json> `
  --spec cases/specs/calculator.spec.json --profile cases/specs/calculator.app.json `
  --policy docs/testing_policy.json `
  --provider transcript --transcript <repair-transcript.json> `
  --cases <演练副本>/tests/t_acc_cases.json --baseline <BASELINE.json> `
  --evidence-dir <证据目录> --rerun-tacc

# 正式基线冻结（成员 6）
py -3 scripts/freeze_baseline.py `
  --workspace deliverables/calculator-auto `
  --spec cases/specs/calculator.spec.json `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --out artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --approved-by human:member6 --reason "policy v2 冻结"
```
