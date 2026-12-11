# T-ACC 失败报告 → 集成级定向返修演练（阶段 C）

> 目的：证明成员 3 的返修桥能读懂成员 6 的 `acceptance_report.json`，在独立演练副本里
> 把真实集成失败定向修好，并且**返修后仍以 T-ACC 为准**：裁判未完成时不会伪报通过。
> 演练副本与 `deliverables/calculator-auto` 最终产物完全隔离。

## 一、演练步骤

1. 用 `build_project.py` 在临时目录重新装配一份 calculator 工程，再复制成独立演练副本；
2. 注入可重复的真实失败：把 `src/calccore/ops.py` 的 `+` 实现改成减法；
3. 重写 G1 清单，按 `contracts/v2/acceptance-report.schema.json` 生成结构化失败报告
   （`00-failed-report.json`，`status=failed / exit_code=1`，行为失败定位到
   `tests.test_ops.OpsTest.test_integer_addition`）；
4. 用 `tacc_repair.py` 执行返修（`--provider transcript`，回复里给出修好的 `ops.py`），
   每轮前后比对 `tests/` 哈希，修完重跑单测/集成/AST 自检；
5. 返修后**重跑真实 T-ACC**（`--rerun-tacc --cases tests/t_acc_cases.json --baseline BASELINE.json`）。

## 二、结果

```text
返修前：Ran 25 tests，FAILED (failures=7)        -> 01-before-unit_tests.txt
返修轮次：1 轮，目标 MOD-M-02，tests_unchanged=True
返修后：Ran 25 tests，OK                          -> 03-after-unit_tests.txt
返修后 T-ACC：exit=3 / status=error
  case_execution passed（33/33）
  coverage passed（ACC 6/6，场景 18/18）
  baseline passed
  t_acc_complete error / NOT_IMPLEMENTED（成员 6 尚未接入 G1/AST/functional_check）
桥结论：pending_tacc —— 自检已绿，但裁判未完成，不能判 passed
```

桥梁证据：`02-report_bridge.json`（报告哈希、分类、目标、每轮前后哈希、测试基线、
自检结果、T-ACC 重跑摘要）；T-ACC 重跑报告：`04-rerun-acceptance_report.json`。

## 三、边界说明

- 失败报告是按冻结 schema 构造的“结构化失败”，因为当前真实 T-ACC 在 `build_report`
  里尚未把 case 失败映射成 `status=failed / exit_code=1`（`t_acc_complete` 仍固定
  `NOT_IMPLEMENTED`，见成员 6 的 `scripts/run_t_acc.py`）；成员 6 接入后，真实失败报告
  可直接喂给同一个 `tacc_repair.py`，桥代码无需改动；
- `BASELINE.json` 的审批人是 `human:member3-rehearsal`，只用于离线演练；
  正式验收必须由成员 6 用 `tacc_baseline.py --approved-by human:member6` 重新冻结；
- 返修桥对 `NOT_IMPLEMENTED`、输入错误、哈希不匹配、覆盖/契约失败一律直接停止，
  不把基础设施问题送模型改业务代码（见 `tests/test_tacc_repair.py`）。

## 四、复跑

```powershell
# 1) 失败报告 -> 返修 -> 自检 -> 重跑 T-ACC
py -3 modules/orchestrator/python/tacc_repair.py `
  --workspace <演练副本> --report <acceptance_report.json> `
  --spec cases/specs/calculator.spec.json --profile cases/specs/calculator.app.json `
  --provider transcript --transcript <repair-transcript.json> `
  --cases <演练副本>/tests/t_acc_cases.json --baseline <BASELINE.json> `
  --evidence-dir <证据目录> --rerun-tacc

# 2) 正式基线由成员 6 冻结
py -3 modules/orchestrator/python/tacc_baseline.py `
  --workspace deliverables/calculator-auto `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --spec cases/specs/calculator.spec.json `
  --out artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --approved-by human:member6 --reason "v1 冻结"
```
