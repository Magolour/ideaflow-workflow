# 验收追溯记录（成员 3 侧）

> 依据：《IdeaFlow 成员 3 完整交付与验收执行文档》阶段 A/F。
> 本文件只记录成员 3 能给出的基线与证据；签收结论仍以成员 6 的 T-ACC 报告和成员 1 的
> PR review/merge 为准。

## 1. 基线（2026-12-11）

| 项 | 值 |
| --- | --- |
| 仓库 | `Magolour/ideaflow-workflow` |
| PR | #21 `feat/member3-tacc-assembly` → `main`（head 以 GitHub 为准，本文件随该 PR 提交）|
| 分支基线 | 已合并 `origin/main` @ `e17e7ab`（成员 6 T-ACC case/coverage/baseline 实现），合并提交 `769af8b` |
| 上一提交 | `ab8f30f`（返修闭环演练证据）|
| 规格 | `SPEC-CALC-AUTO-001` v1，`cases/specs/calculator.spec.json`，SHA-256 `03e887fa93231de9f248bc7a52ab4f3ee00a42017dceeb7334e9653505f26285` |
| 产品画像 | `cases/specs/calculator.app.json`，SHA-256 `e2dc5b1f6fc07c90893fbd471ab167ba6f84381f5cf5b69c62fd367989fef9db` |
| 考纲 | `POLICY-IDEAFLOW-TACC` v1，`docs/testing_policy.json`，SHA-256 `ead290ad42e160d8d69b68dc94dc3cd8ba260ac99a88be5e060b2c222b19e782` |
| 骨架 | `SCF-CALC-AUTO-001` revision 1，SHA-256 `d1dcece52296e252a52da2e65086308ae2dbde48ca8c102c958c3f9423068eaf` |
| 成品清单 | `MAN-CALC-AUTO-001` stage `verified`，SHA-256 `283752b2edfd0a13c036081b1082c6bb819bd88f0b3c13e4a2a14bb0cf1f894b` |
| 工程清单 | `deliverables/calculator-auto/manifest.json`，SHA-256 `2270769ef12f7171ddeb3d85592495056bc4897ea963467c14cbdbde5906a819` |
| T-ACC 用例映射 | `tests/t_acc_cases.json`，SHA-256 `28f414b434f154727a187ee5f7d0ddd25ededa1d36f87cd184d1536142f59e63`（33 条：25 unit + 8 CLI external）|
| T-ACC 基线 | `BASELINE-8086c3e7f6723705` v1，SHA-256 `a6ae5db8273d56bc706b80db6925db56e01f4bffe8a5c8092f5134a27e84a964`（演练审批人 `human:member3-rehearsal`，正式验收需成员 6 重新冻结）|

运行/尝试编号：构建 `RUN-CALC-AUTO-001`；功能 `FC-A1`；G1 `G1-A1`；
T-ACC `TACC-CASES-A1`（报告 SHA-256 `2c2e20ce84f9de1eafbccfd78d25773cfa767396834b68a8cbcd43405847328c`）。

## 2. 证据索引

| 证据 | 路径 |
| --- | --- |
| 构建/自检 | `deliverables/calculator-auto-evidence/{stage_log,checks,build_summary,unit_tests,integration_tests}.json|txt` |
| 功能验收（11/11）| `deliverables/calculator-auto-evidence/functional/FC-A1/`（SHA-256 `f01c4f96…`）|
| G1（passed）| `deliverables/calculator-auto-evidence/g1/report.json`（SHA-256 `19a256fa…`）|
| T-ACC（33/33、6/6、基线一致，exit 3）| `deliverables/calculator-auto-evidence/tacc/TACC-CASES-A1/acceptance_report.json` |
| 单模块返修演练 | `deliverables/calculator-auto-evidence/repair-drill/` |
| 集成级返修演练（报告驱动）| `deliverables/calculator-auto-evidence/tacc-repair-drill/` |
| 返修日志 | `deliverables/calculator-auto-evidence/repair_log.json`、`tacc-repair-drill/02-report_bridge.json` |

## 3. 对照“必须补齐项”的状态

| 执行文档要求 | 负责人 | 状态 |
| --- | --- | --- |
| 阶段 B：完成 T-ACC 裁判 | 成员 6 | **进行中**：case 执行、覆盖、基线已实现并通过本工程；`t_acc_complete`（G1/AST/functional_check）仍 `NOT_IMPLEMENTED`，整体 exit 3 |
| 阶段 C：T-ACC 失败明细接通集成返修 | 成员 3 | **已完成**：`tacc_repair.py` + `tests/test_tacc_repair.py`（15 项）+ `tacc-repair-drill/`；`NOT_IMPLEMENTED`/哈希不符/覆盖契约失败一律 fail-closed |
| 阶段 D：工作台真实体验 | 成员 3/4/5 | **未完成（缺凭据）**：本机无模型 key，验收 B 候选产物为离线回放 provider 生成；已如实标注，不冒充真实模型体验 |
| 阶段 E：干净目录验收 B | 成员 4/6/1 | **待正式执行**：成员 3 已交付工程并完成离线干净目录复跑（6 CLI、400/400、25 用例）；需成员 4 在空目录重建、成员 6 跑真实 T-ACC、成员 1 签收 |
| 阶段 F：证据/PR/签收 | 成员 3/6/1 | 证据包已就绪；PR 描述见对话交付稿（本机无 GitHub API 凭据，未直接改 PR 正文）；签收待成员 6/1 |

## 4. 成员 3 对 T-ACC 环境约定的确认（`docs/TACC_ENVIRONMENT.md` §10.1）

- 接受“空 `requirements.lock`（可含注释）表示无第三方依赖；缺锁判输入错误 2”；
- 本工程只使用标准库 `unittest`，锁文件为空，符合该约定；
- 接受“锁文件需同时包含运行依赖与测试依赖”；本工程无第三方依赖，因此无需追加测试依赖；
- 正式验收的基线由成员 6 用 `modules/orchestrator/python/tacc_baseline.py --approved-by human:member6` 冻结。

## 5. 仍需其他人完成（成员 3 不能代替）

1. 成员 6：接入 `t_acc_complete`（G1、AST、functional_check），让 T-ACC 在全部检查通过时
   返回 0/`passed`；届时用 `tacc_repair.py --rerun-tacc` 复跑即可得到最终结论；
2. 成员 4：在空目录沙箱里重建工程、冻结正式基线并调起 T-ACC；
3. 成员 1：复核 PR 描述与证据、签收并授权合入 main；
4. 成员 3（待有凭据时）：补工作台真实模型体验。
