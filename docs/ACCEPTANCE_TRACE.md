# 验收追溯记录（成员 3 侧）

> 依据：《IdeaFlow 成员 3 完整交付与验收执行文档》阶段 A/F。
> 本文件只记录成员 3 能给出的基线与证据；签收结论仍以成员 6 的 T-ACC 报告和成员 1 的
> PR review/merge 为准。
> 更新时间：2026-12-13（已 rebase 到 `origin/main` @ `6c159dd`，policy v2 完整门禁）。

## 1. 基线

| 项 | 值 |
| --- | --- |
| 仓库 | `Magolour/ideaflow-workflow` |
| PR | #21 `feat/member3-tacc-assembly` → `main`（head 以 GitHub 为准，本文件随该 PR 提交）|
| 主线基线 | `origin/main` @ `6c159dd`（policy v2 + 完整 T-ACC 门禁 + 成员 4 自愈管道）|
| 规格 | `SPEC-CALC-AUTO-001` v1，`cases/specs/calculator.spec.json`，SHA-256 `03e887fa93231de9f248bc7a52ab4f3ee00a42017dceeb7334e9653505f26285` |
| 产品画像 | `cases/specs/calculator.app.json`，SHA-256 `e2dc5b1f6fc07c90893fbd471ab167ba6f84381f5cf5b69c62fd367989fef9db` |
| 考纲 | `POLICY-IDEAFLOW-TACC` **v2**，`docs/testing_policy.json`，SHA-256 `c8496f377706ed322f075211736b0d8554580102041a2a20b798e10820155c83` |
| 骨架 | `SCF-CALC-AUTO-001` revision 1，SHA-256 `d1dcece52296e252a52da2e65086308ae2dbde48ca8c102c958c3f9423068eaf` |
| 成品清单 | `MAN-CALC-AUTO-001` stage `verified`，SHA-256 `d930bd12577e53e8a1b7bc34d82a109a7b3341b625cf3c72161e2f4cef73bcff` |
| 工程清单 | `deliverables/calculator-auto/manifest.json`，SHA-256 `a27223fa012606292e897ce68104a94ee723ad10a69a275558350dc68899fc92` |
| T-ACC 用例映射 | `tests/t_acc_cases.json`，SHA-256 `28f414b434f154727a187ee5f7d0ddd25ededa1d36f87cd184d1536142f59e63`（33 条：25 unit + 8 CLI external）|
| T-ACC 基线 | `BASELINE-bd83c304eddd109b` v1，SHA-256 `1c29bc142f1c3c35ac8db92c6a49ad5f2e4e63e5a1109e206eea6bf018cce754`（演练审批人 `human:member3-rehearsal`）|

运行/尝试编号：构建 `RUN-CALC-AUTO-001`；功能 `FC-A1`；G1 `G1-A1`；
T-ACC `TACC-V2-A1`（`status=passed / exit=0`，报告 SHA-256
`de63eaa3d9a42b61179f2765c9023c3bb8d44ac34f8151ab18e4da041c24d0b2`）。

## 2. 证据索引

| 证据 | 路径 |
| --- | --- |
| 构建/自检 | `deliverables/calculator-auto-evidence/{stage_log,checks,build_summary,unit_tests,integration_tests}.json|txt` |
| 功能验收（11/11）| `deliverables/calculator-auto-evidence/functional/FC-A1/`（SHA-256 `7f07a1e9…`）|
| G1（passed）| `deliverables/calculator-auto-evidence/g1/report.json`（SHA-256 `a5d301cf…`）|
| T-ACC（policy v2，passed）| `deliverables/calculator-auto-evidence/tacc/TACC-V2-A1/acceptance_report.json` |
| T-ACC（wordcount，passed）| `deliverables/wordcount-auto-evidence/tacc/TACC-V2-A1/acceptance_report.json`（SHA-256 `6a3ed2dc…`）|
| 单模块返修演练 | `deliverables/calculator-auto-evidence/repair-drill/` |
| 集成级返修演练（报告驱动）| `deliverables/calculator-auto-evidence/tacc-repair-drill/`（返修后重跑 T-ACC passed）|
| 返修日志 | `deliverables/calculator-auto-evidence/repair_log.json`、`tacc-repair-drill/02-report_bridge.json` |

## 3. 对照“必须补齐项”的状态

| 执行文档要求 | 负责人 | 状态 |
| --- | --- | --- |
| 阶段 B：完成 T-ACC 裁判 | 成员 6 | **已完成**：policy v2 冻结、完整门禁实现；本工程 calculator 与 wordcount 均 `passed / exit 0` |
| 阶段 C：T-ACC 失败明细接通集成返修 | 成员 3 | **已完成**：`tacc_repair.py` + `tests/test_tacc_repair.py` + `tacc-repair-drill/`（失败 → 返修 → 重跑 T-ACC passed）|
| 阶段 D：工作台真实体验 | 成员 3/4/5 | **未完成（缺凭据）**：本机无模型 key，验收 B 候选产物为离线回放 provider 生成；已如实标注，不冒充真实模型体验 |
| 阶段 E：干净目录验收 B | 成员 4/6/1 | **技术门禁已过，正式签收待执行**：T-ACC 全项 passed；需成员 6 用正式身份重新冻结基线、成员 4 空目录重建复跑、成员 1 签收 |
| 阶段 F：证据/PR/签收 | 成员 3/6/1 | 证据包已就绪；PR 描述已备好文本（本机无 GitHub API 凭据，待粘贴）；签收待成员 6/1 |

## 4. 成员 3 对 T-ACC 环境约定的确认（`docs/TACC_ENVIRONMENT.md`）

- 接受“空 `requirements.lock`（可含注释）表示无第三方依赖；缺锁判输入错误 2”；
- 本工程只使用标准库 `unittest`，锁文件为空，符合该约定；
- 接受“锁文件需同时包含运行依赖与测试依赖”；本工程无第三方依赖，因此无需追加测试依赖；
- 正式验收的基线由成员 6 用 `scripts/freeze_baseline.py --approved-by human:member6` 冻结。

## 5. 仍需其他人完成（成员 3 不能代替）

1. 成员 6：用正式身份重新冻结基线并复核 `TACC-V2-A1` 报告；
2. 成员 4：在空目录沙箱里重建工程、调起 `scripts/run_t_acc.py` 完成正式 attempt；
3. 成员 1：复核 PR 描述与证据、签收并授权合入 main；
4. 成员 3（待有凭据时）：补工作台真实模型体验。
