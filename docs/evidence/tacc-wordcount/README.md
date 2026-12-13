# wordcount-auto 端到端证据

- 来源：PR #21 `feat/member3-tacc-assembly`，`deliverables/wordcount-auto`
- 规格：同分支 `deliverables/wordcount-auto-evidence/source/spec.json`
- 基线：`baseline.json`，由 `scripts/freeze_baseline.py` 在工程外冻结
- 报告：`attempt/acceptance_report.json`

复现命令：

```bash
python scripts/freeze_baseline.py \
  --workspace <wordcount-auto> \
  --spec <spec.json> \
  --out docs/evidence/tacc-wordcount/baseline.json \
  --approved-by human:member6

python scripts/run_t_acc.py \
  --workspace <wordcount-auto> \
  --spec <spec.json> \
  --out docs/evidence/tacc-wordcount/attempt/acceptance_report.json \
  --baseline docs/evidence/tacc-wordcount/baseline.json
```

结果：`status=passed`，`exit_code=0`，4 条 ACC、12 个 case，
functional_check / G1 / anti_shell / entry_behavior / integrity /
case_execution / coverage / baseline 全部 passed。

注意：基线绑定当前产物与 policy v2；产物或测试变化后需要重新冻结。
