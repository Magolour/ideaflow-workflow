# 返修闭环演练证据（不参与交付产物）

> 目的：证明“报错 → 结构化失败 → 定向返修 → 复跑 → 收口”真的能跑通，而不是只有 happy path。
> 演练对象：同一份 `cases/specs/calculator.spec.json`，但**故意**让 `MOD-M-02`（求值模块）
> 的 provider 回复写错（把 `+` 实现成减法、不支持优先级），再对比“关闭返修”和“开启返修”。

## 演练步骤

1. 用错误模块装配（`--max-unit-rounds 0`）：单测与集成测试失败，`finalize` 不通过，
   产物保持 `stage=draft`，构建抛 `ASSEMBLY_NOT_VERIFIED`；
2. 保留失败现场：`01-failing_unit_tests.txt`、`01-stage_log.json`；
3. 开启单模块返修（≤2 轮）：流水线把失败堆栈回喂 provider，**只改 `src/calccore/ops.py`**，
   测试基线不变；复跑后单测/集成/探活全绿，`app_manifest.stage=verified`；
4. 返修记录与复跑证据：`02-repair_log.json`、`02-stage_log.json`、`02-unit_tests.txt`、
   `02-integration_tests.txt`、`02-build_summary.json`、`02-checks.json`。

## 结论

```text
01（关闭返修）：unit FAILED（test_integer_addition: -1.0 != 7）、integration FAILED → BuildError
02（开启返修）：unit_repair_round_1 started → passed；self_check passed；manifest verified
```

- 返修层级：`unit`（单模块），轮次 1，目标 `MOD-M-02`，`changed=true`；
- 返修只改业务源码，`tests/` 哈希基线复核通过（`repair.py` 的 `TEST_MUTATION` 守卫）；
- 复跑后返修记录为空的产品见 `deliverables/calculator-auto-evidence/repair_log.json`
  （正式交付产物首跑即绿，0 次返修）。

复现：

```powershell
# 结构见 docs/MEMBER3_ASSEMBLY.md 第 5 节；脚本化版本见 tests/test_build_project.py
# 的 test_unit_repair_loop_fixes_wrong_module（同样的 buggy ops + repair 回复）
```
