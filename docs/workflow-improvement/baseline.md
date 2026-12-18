# 工作流改进：当前基线与缺口

更新：2026-12-17。记录当前代码已经落地和仍待完成的部分；未验证的能力不标为已完成。

## 基线

- 分支基线：`mem6/workflow-improvements`（基于 `main@f62277a`，含标准规格配对画像、Windows 编码/进程树修复与 CI 修复）。
- 新增或修改的核心文件：
  - `contracts/v2/execution.schema.json`、`contracts/v2/evidence.schema.json`、`contracts/v2/openapi.yaml`
  - `modules/orchestrator/python/file_scope.py`、`execution_contract.py`、`process_capture.py`、`model_failure.py`、`change_control.py`、`delivery_packet.py`
  - `modules/orchestrator/python/agent.py` 及计划/骨架/装配相关调用点
  - `modules/visualization/server.py`、`modules/visualization/web/app.js`
  - 新增测试：`tests/test_workflow_controls.py`、`eval/workflow_smoke.py`
- 验证入口：`python scripts/ci_guard.py`（root / requirements / visualization / orchestrator 四组）。

## 任务状态

| 任务 | 状态 | 当前落点与剩余缺口 |
| --- | --- | --- |
| T00 现场盘点 | 部分完成 | 本文件；接手时以最新 `git status` 和测试结果为准 |
| T01 最小契约增量 | 已完成最小增量 | `execution.schema.json`（attempt / inputPin / deliveryGate / changePreview）、`evidence.schema.json` 新字段、OpenAPI 新接口与 Progress 字段；旧字段保持兼容 |
| T02 需求角色与决定 | 部分完成，需求主体暂未改 | `modules/requirements/ideaflow/agents.py` 增补角色边界提示词；讨论收敛/错误分类仍由需求模块后续处理 |
| T03 文件范围与写所有权 | 已接通 | `file_scope.py` 路径规范化/Windows 保留名/glob 交集；`plan_review.py` 增加 `WRITE_SCOPE_OVERLAP`；`agent.py` 派发时按写范围串行，完成后释放；任务收尾释放活跃所有权 |
| T04 变更分级与工程摸底 | 部分完成 | `change_control.py` 提供 T0–T3 分级、只读工程接口清单与影响分析；需求入口流程未改动 |
| T05 冻结输入与计划质量 | 部分完成 | `execution_contract.inputs()` 冻结 spec/plan/scaffold 指纹；批准计划/执行前校验过期；现有源码进入 codegen 上下文；规格修订后重建骨架与计划 |
| T06 尝试身份与幂等派发 | 核心完成 | 每个任务分配 `DSP-*` dispatch_id；旧/重复回执被拒绝或幂等；任务处理/尝试写入 `attempts/`；恢复存档时活跃执行标 `unknown` 并暂停，禁止直接重派 |
| T07 模型故障、超时与预算 | 部分完成 | 新增 `model_failure.py`、401/402/403 与额度/认证分类、模型调用预算、角色路由；进程捕获统一走进程树边界；需求模块内部错误分类未全面替换 |
| T08 分层验证与返修 | 部分完成 | 依赖检查要求上游测试任务通过；`codegen` 失败区分 provider/generation；独立 T-ACC 仍为最终裁判；`T{n}R` 评审任务仍是人工证据 |
| T09 证据身份与后端交付门 | 核心完成 | `delivery_gate()` 校验当前工程哈希、报告哈希、政策/基线哈希、任务完成状态与未决人工门；新增 `/api/delivery/check`、`/api/delivery/confirm`，签收前服务端重新核对并拒绝过期证据 |
| T10 变更、影响与增量失效 | 部分完成 | `/api/change/preview` 只读影响预览，`/api/change/confirm` 校验工程/计划基线后重开受影响任务；支持已签核下一版规格修订并保留无关完成项；深度增量失效仍需扩展 |
| T11 工作台展示与操作 | 部分完成 | 交付门禁卡、重新验收按钮、变更预览/确认弹窗、规格修订入口、任务执行尝试与证据状态展示；真实浏览器端到端截图尚未补齐 |
| T12 可重建变更包 | 核心完成 | `delivery_packet.py` 从结构化事实生成 proposal/prd/spec/tasks/test/evidence 视图；下载 zip 内写入 `docs/changes/<plan>/` 与验收报告，且不导出 `.env*` |
| T13 原子保存与恢复 | 部分完成 | 状态/尝试使用原子替换；存档恢复保留字段兼容；执行中任务恢复为 `process_state=unknown` 并暂停；旧存档兼容测试保留 |
| T14 真实评估与文档收口 | 部分完成 | 新增 `eval/workflow_smoke.py`，离线回放 wordcount/calculator 均通过（含证据过期后阻断签收检查）；完整真实模型评估与最终清单待补 |
| T15 后续增强 | 未做 | 多 worktree、多框架、记忆、巡检、SQLite 等按方案登记为可选，不默认实施 |

## 当前测试证据

- `tests/test_workflow_controls.py`：9 条通过（写范围串行、旧回执拒绝、重复完成幂等、变更预览只读/基线过期、服务端签收校验、报告篡改与输入冻结、zip 派生文档与密钥排除、变更分级、HTTP 全链路、下一版规格修订）。
- `eval/workflow_smoke.py --out <新目录>`：wordcount 与 calculator 离线回放均 `passed=true`（含验收后修改源码使旧证据失效检查）。
- 完整四组门禁（`python scripts/ci_guard.py`）：root **633**、requirements **398**、visualization **67**、orchestrator **104**，失败/错误/跳过均为 0，全部 `passed`。
- 定向回归：`tests/test_workbench_tacc_wiring.py`、`tests/test_workbench_entry.py`、`tests/test_contracts.py`、`tests/test_named_saves.py`、`tests/test_orchestrator_v2.py`、`tests/test_orchestrator_cli_bot.py`、`tests/test_scheduling.py`、`tests/test_visualization.py` 均已通过。

## 编码规范与评审节点（2026-12-17 追加）

- `modules/orchestrator/python/style_gate.py`：确定性 PEP8 风格门禁（项目约定最大行宽 100 字符，规则编号 `STYLE-E501/W191/W291/W293/W292/W391/E401/E711/E712/E722`），纯标准库实现，跨平台结果一致。
- 提示词：`codegen.py` 的单文件/骨架编码提示词与 `repair.py` 的返修提示词都带规范条款与规则编号；`testgen.py` 生成的单测自动换行并过风格门禁。
- 落盘校验与修复闭环：`codegen.generate_scaffolded` 遇规范问题先带结构化问题回修一次并复查，仍不合格以 `STYLE_VIOLATION` 拒绝落盘；`repair.apply_module_repair` / `apply_integration_repair` 做同样的一次规范回修与拒绝；代码生成与 T-ACC/返修路径共用该门禁。
- 评审节点：`review_gate.py` 把 `T{n}R` 做成真正的确定性结构化评审（不再走模型自评）：
  - 输出 `reviews/<taskId>.json`，含 `reviewer`、`style_version`、`files`、`issues[]`（`rule/severity/file/line/column/message`）、`counts`、`status`；
  - 评审内容覆盖模块源码/单测的风格门禁、骨架导出与 import 契约、单测质量底线；
  - 评审发现 blocking 问题时在自动执行模式下进入最多 2 轮定向返修后再复评，仍不通过才失败并开门；没有可验证骨架/源码时明确转人工评审或保留 `manual` 未验证证据，不自动标通过；
  - 评审通过证据 `command=review:deterministic`，`_own_acceptance` 可识别为 `passed`。

## 最终全项目 LLM 语义评审（2026-12-17 追加）

- `modules/orchestrator/python/project_review.py`：T-ACC 通过后、交付确认前的独立全项目语义评审。
  - 输入：已确认规格（决策/模块/接口/映射/ACC/非目标）、实际工程文件清单与带行号源码（按语言/文件大小截断保护）、产品清单/骨架、任务状态与 T-ACC 证据、已有评审报告；技术栈从文件和清单自动识别，不绑定 Python/CLI。
  - 评审维度：需求与 ACC 覆盖、功能语义、边界与异常、范围约束、接口/装配一致性、质量与安全、测试与证据一致性、交付可用性。
  - 输出 `reviews/final-review.json` 与 `.md`；每条 finding 必须带 `severity/rule/file/line/evidence`（可选 `requirement_refs/acceptance_refs/suggestion`）；必须为规格中的每个 ACC 给出 `covered/missing/mismatch` 与证据。
  - 程序校验：JSON 结构、真实文件与行号、规格内需求/ACC 引用、ACC 全覆盖、verdict 与 blocking/未覆盖一致性；输出不合格会带校验错误重试一次，仍不合格记 `manual_required`，不会判 passed。
  - 门禁：`delivery_gate()` 要求当前最终评审 status=passed 且报告文件哈希未变；T-ACC 失败不进入最终评审；评审模型不可用/失败也标 `manual_required` 并阻断交付，不能静默通过。
  - 角色：新增 `final_review` 模型角色（编排 API 角色与 CLI 角色表），可通过独立 CLI/模型配置；报告与评审器信息随交付包导出（`final-review.json/.md`）。

## 明确未做/风险

- 需求讨论阶段的标准澄清、阻断收敛与需求模块内模型错误分类仍按既有模块推进，未借本次改造重写。
- `T{n}R` 评审节点是确定性的风格/契约/测试质量评审；最终 `final_review` 才是模型语义评审，两者都不替代 T-ACC 确定性验收。
- 最终评审当前只读发现并阻断交付/提示重新验收，尚未自动把最终评审 findings 路由为返修任务；如需自动修复可后续接入。
- 交付包中的 Markdown 是当前结构化状态的投影，不是独立的第二事实源；涉及新增需求条目/脱敏仍需在真实项目字段上核对。
- 真实模型下最终评审、规格修订、文件范围冲突与交付复验的完整体验尚未跑真实模型全链路（当前行为验证主要用 mock/离线回放与 HTTP 集成；离线回放 provider 会生成结构化评审夹具）。
