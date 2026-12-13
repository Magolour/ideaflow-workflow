# 自动装配证据索引

- 规格：`SPEC-WORDCOUNT-001` v1
- 骨架：`SCF-WORDCOUNT-001` revision 1
- 成品清单：`MAN-WORDCOUNT-001` stage `verified`
- 入口：`main.py`
- provider：`transcript`（业务源码由模型/回放 provider 生成，装配由流水线完成）
- 模块：3 个；定向返修：0 次

## 文件

| 路径 | 内容 |
| --- | --- |
| `stage_log.json` | 阶段 1→3、自检、收口的时间线 |
| `unit_tests.txt` / `integration_tests.txt` | 工程单测与集成测试完整输出 |
| `health_check.txt` | 探活命令与结果 |
| `checks.json` | 自检结构化结果（单测/集成/探活/使用示例）|
| `repair_log.json` | 两级定向返修记录（空表示首跑全绿）|
| `build_summary.json` | 规格/骨架/考纲版本、模块哈希、provider 调用、返修轮次 |
| `source/` | 本次使用的规格、产品画像与回放记录 |

外部验货证据（成员 6/1 口径，需在构建后单独执行）：

| 路径 | 内容 |
| --- | --- |
| `tacc/TACC-V2-A1/` | policy v2 完整 T-ACC：`status=passed / exit=0`，8 项检查全 passed（零计算器逻辑）|
| `tacc/BASELINE.json` | T-ACC 测试基线（演练审批人 `human:member3-rehearsal`）|

结论口径：本目录证明“装配 + 自检”通过；最终签收以成员 6 的 T-ACC 报告与成员 1 的批准为准。
