# `cases/specs/` 规格样本目录说明

本目录同时存放 **官方权威标准规格** 与 **流水线离线回归夹具**，分工口径如下，请勿混用或误删：

| 文件 | `spec_id` | 定位与用途 |
|---|---|---|
| **`calculator.standard.spec.json`** | `SPEC-CALC-001` | **仓库官方标准计算器规格（组长签发权威版）**。完整保留 6 条需求（`R-01`~`R-06`）、6 条决策、多对多映射、4 模块结构化接口、6 条可量化验收标准、工期估算与真实 SHA-256 哈希；已清理旧版 `cmd: py_compile` 并对齐 v2.6 自动装配入口 `main.py`。适用于工作台真模型 / CLI Bot 端到端实测与标准演示。 |
| `calculator.spec.json` + `calculator.app.json` + `calculator.transcript.json` | `SPEC-CALC-AUTO-001` | 成员 3 自动装配流水线与 `T-ACC` 返修演练的**离线回放回归夹具**（强绑定既有 `deliverables/calculator-auto-evidence/` 哈希链与 `tests/test_*` 回归用例）。仅供 CI 回归，不作为对外标准规格。 |
| `wordcount.spec.json` + `wordcount.app.json` + `wordcount.transcript.json` | `SPEC-WORDCOUNT-001` | 非计算器通用性验证样例（用于证明编排器与总装流水线零计算器硬编码）。 |

## 变更红线

- 任何官方标准规格（`*.standard.spec.json`）或功能验收考题（`cases/functional/*.case.json`）的修改，必须先经组长（成员 1）与验收负责人（成员 6）共同确认，禁止开发侧单方面修改。
- 修改规格正文后必须通过 `spec_gate.spec_body_hash` 重新计算 `hash` 与 `review.audit.hash`，并跑通 `tests/test_workbench_entry.py`。
