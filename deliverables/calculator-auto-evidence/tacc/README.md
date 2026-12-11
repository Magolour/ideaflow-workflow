# T-ACC 用例执行与基线（成员 3 演练）

> 说明：本目录是成员 3 用成员 6 的 `scripts/run_t_acc.py` 对
> `deliverables/calculator-auto` 做的一次**真实用例执行**，不是最终验收结论。

## 文件

| 文件 | 内容 |
| --- | --- |
| `TACC-CASES-A1/acceptance_report.json` | T-ACC 报告：`case_execution` 33/33 passed、`coverage` ACC 6/6 + 场景 18/18 passed、`baseline` passed；`t_acc_complete` 仍 `NOT_IMPLEMENTED`，整体 `status=error / exit=3` |
| `TACC-CASES-A1/acceptance_cases.json` | 33 条用例的逐条执行证据 |
| `BASELINE.json` | 测试基线（`BASELINE-8086c3e7f6723705`，审批人 `human:member3-rehearsal`，仅供演练）|

## 为什么退出码是 3

成员 6 的 `run_t_acc.py` 已实现 case 执行、覆盖与基线检查，但 `t_acc_complete`
检查器仍固定返回 `NOT_IMPLEMENTED`（G1 / AST / functional_check 尚未接入）。
这不是本工程失败，也不能当作 A 级验收通过；成员 6 接入后，用同一命令重跑即可。

## 正式复跑（成员 6/1）

```powershell
# 1) 正式基线：必须由成员 6 审批冻结（工程目录之外）
py -3 modules/orchestrator/python/tacc_baseline.py `
  --workspace deliverables/calculator-auto `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --spec cases/specs/calculator.spec.json `
  --out artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --approved-by human:member6 --reason "v1 冻结"

# 2) 唯一门禁入口
py -3 scripts/run_t_acc.py --workspace deliverables/calculator-auto `
  --spec cases/specs/calculator.spec.json --policy docs/testing_policy.json `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --baseline artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --out artifacts/acceptance-b/<RUN_ID>/acceptance_report.json `
  --attempt-id <ATTEMPT_ID>
```
