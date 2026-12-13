# T-ACC 门禁与基线（policy v2）

> 这是成员 3 用成员 6 的 `scripts/run_t_acc.py`（policy v2）对
> `deliverables/calculator-auto` 做的完整门禁，报告为 `passed / exit 0`。

## 文件

| 文件 | 内容 |
| --- | --- |
| `TACC-V2-A1/acceptance_report.json` | `status=passed / exit=0`；functional_check、g1_engineering、anti_shell、entry_behavior、integrity、case_execution（33/33）、coverage（6/6、18/18）、baseline 全部 passed |
| `TACC-V2-A1/acceptance_cases.json` | 33 条用例逐条执行证据 |
| `BASELINE.json` | 测试基线 `BASELINE-bd83c304eddd109b`（审批人 `human:member3-rehearsal`，仅供演练）|

## 正式验收

本次报告的基线审批人是成员 3 的演练身份。正式验收要求：

1. 成员 6 用 `scripts/freeze_baseline.py --approved-by human:member6` 在工程外重新冻结基线；
2. 成员 4 在全新空目录重建工程并调起 `scripts/run_t_acc.py`（`--cases` + 新基线）；
3. 成员 6 复核报告、成员 1 签收。

```powershell
# 1) 正式基线（工程目录之外，拒绝覆盖）
py -3 scripts/freeze_baseline.py `
  --workspace deliverables/calculator-auto `
  --spec cases/specs/calculator.spec.json `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --out artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --approved-by human:member6 --reason "policy v2 冻结"

# 2) 唯一门禁入口
py -3 scripts/run_t_acc.py --workspace deliverables/calculator-auto `
  --spec cases/specs/calculator.spec.json --policy docs/testing_policy.json `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --baseline artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --out artifacts/acceptance-b/<RUN_ID>/acceptance_report.json `
  --attempt-id <ATTEMPT_ID>
```
