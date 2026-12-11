# 单模块返修闭环演练证据（阶段 2）

> 目的：证明“单测失败 → 失败堆栈回喂 → 只改业务源码 → 复跑 → 收口”能闭环，且失败时不会伪造通过。
> 演练对象与最终产物隔离：在临时目录重新装配同一份规格，故意让 `MOD-M-02` 的 provider
> 回复写错（把 `+` 实现成减法、不支持优先级）。

## 一、演练步骤

1. 关闭返修（`max_unit_rounds=0`）装配：单测/集成失败，`finalize` 不通过，抛
   `ASSEMBLY_NOT_VERIFIED`；保留失败现场 `01-failing_unit_tests.txt`、`01-stage_log.json`；
2. 开启单模块返修（≤2 轮）：失败堆栈回喂 provider，**只改 `src/calccore/ops.py`**，
   测试基线不变；复跑后单测/集成/探活全绿，`app_manifest.stage=verified`；
3. 返修记录与复跑证据：`02-repair_log.json`、`02-stage_log.json`、`02-unit_tests.txt`、
   `02-integration_tests.txt`、`02-build_summary.json`、`02-checks.json`。

## 二、结果

```text
01（关闭返修）：Ran 25 tests，FAILED (failures=4, errors=3) → BuildError ASSEMBLY_NOT_VERIFIED
02（开启返修）：unit_repair_round_1 started → passed；self_check passed；manifest verified
返修记录：level=unit, round=1, target=MOD-M-02, changed=true, tests_unchanged=true
```

- 单模块返修只改业务源码，`tests/` 哈希基线前后一致（`repair.py` 的 `TEST_MUTATION` 守卫）；
- 复跑后工程自带 25 条用例全绿，集成测试 4 条全绿；
- 正式交付产物首跑即绿、0 次返修（见 `../repair_log.json`）。

## 三、复跑

```powershell
py -3 -m unittest tests.test_build_project.RepairLoopTest.test_unit_repair_loop_fixes_wrong_module
```

该测试用同样的 buggy 模块 + 修复回复验证闭环（不覆盖最终产物）。
