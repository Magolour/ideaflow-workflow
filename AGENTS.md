# IdeaFlow 仓库规则

本仓库是团队课程作业：需求讨论 → 规格/PRD → 任务拆解与编排 → 自动装配 → T-ACC 验收 → 可视化。成员日常只改自己模块，跨模块契约先对齐 `contracts/` 与对应负责人。

## 检查与提交

- 合并前跑仓库聚合门禁：`python scripts/ci_guard.py`（根仓、requirements、visualization、orchestrator 四组；不允许跳过/零用例）。
- 迭代时只跑改动涉及的定向测试，例如：
  - 编排/装配/执行器：`python -m pytest tests/test_workbench_entry.py tests/test_workbench_tacc_wiring.py tests/test_observability.py tests/test_testgen.py -q`
  - 需求模块：`cd modules/requirements && python -m pytest tests -q`（模块测试依赖 cwd，统一在模块目录下跑）
- 测试必须调用真实入口/真实代码；不要用静态文案、样例原句特判或只断言退出码来充数。修 bug 时优先补一条“回滚修复必失败”的小用例，不为样例堆十几条重复用例。
- 不改他人模块的测试断言来让测试变绿；确需修改走契约/审批流程。

## 契约与红线

- `cases/specs/*.standard.spec.json` 与 `cases/functional/*.case.json` 是对外标准规格/考题，改动必须先经组长与验收负责人确认。
- 标准规格有配套 `*.app.json` 产品画像（如 `calculator.standard.app.json`）；改标准规格正文后必须同步画像并用 `spec_gate` 重算哈希，再跑 `tests/test_workbench_entry.py`。
- 角色与产物边界：`proposal.md` 是讨论纪要与审查过程记录；讨论围绕同一份结构化需求基线持续修订、复核并通过发布门禁后，可由 `agent_consensus` 自动发布 `baseline` 与 CONFIRMED 的 `prd.md`，也允许附加人工确认来源。未通过门禁或未发布的基线/快照不得进入编排/编码；门禁失败必须保存结果并停止，不得伪造共识。
- 验收口径以 `docs/testing_policy.md` 与 `docs/testing_policy.json` 为准；ACC 必须可回溯到用例与证据。

## 踩过的坑（不要再犯）

- **模型/供应商故障要分类**：HTTP 401/402/403、余额不足、未配置属于不可重试故障，应立即保存检查点并停止调用链，不要包装成“模型输出不合格”后按每个 item 逐个重试放大（见 `modules/requirements/ideaflow/agents.py`）。
- **证据必须诚实**：`manual` 证据 `exit_code` 固定 `-1`，不能写成 0；没配模型/命令失败时不静默降级为成功；执行超时必须结束整棵进程树（Windows `taskkill /T /F`，POSIX 进程组）。
- **Windows 输出编码**：子进程输出不能只按 UTF-8 解码；先 UTF-8，失败回退本地编码（GBK），否则“命令不存在”识别和中文摘要都会错。
- **不要用文本特判替代规则**：需求门禁曾针对计算器文案写死“输入格式示例”“除以零→除零”等匹配；修讨论/门禁逻辑时优先通用规则 + 不变量，避免换需求就复发。
- **讨论闭环与发布门禁**：讨论阶段不阻塞等待人工逐题答复；协调者按策略自动裁决，但用户硬约束不可改写。异议接受必须有实际修改并由提出者或独立角色复核，旧版本评审在需求变化后自动失效；PRD 必须从唯一需求基线生成，禁止泛化验收兜底。
- **验收单一真相源**：冻结需求上的验收（含 `AC-*` 编号、输入与预期）进入快照后，必须转换为带 `ACC-*` 稳定编号、来源哈希和模块映射的结构化验收契约；规格、产品画像、单测、外部用例和 T-ACC 只能映射/执行这些验收，不能重新编写泛化的验收含义。需求引用清理（如 `R-001 → R-01`）放在冻结前并在门禁检查 `references_valid`，不得误改 `AC-R001-01` 这类验收编号。
- **项目类型边界**：生成、装配和验收不得默认所有项目都是 CLI；`project_adapters.py` 是类型适配边界，新规格在 `app_type` 冻结类型（标准旧规格按已知 spec_id 兼容）。当前支持 Python CLI 与「Python HTTP 后端 + HTML/CSS/JS 前端」Web（Web 需 `web.backend` 导出 `handle_request(method, path, payload) -> (status, body)`，`web.checks` 覆盖每条 ACC 的 normal/boundary/error 且含浏览器检查）；library/GUI/移动端等未登记类型必须提前明确拒绝，不能静默落入 CLI。T-ACC case 的 `executor` 支持 cli/http/page/browser，Web 用例通过同一适配器启动服务、执行并收集证据。
- **基线实体与前置条件口径**：一次协调修订可原子修改需求、产品范围、假设、决定和本版默认决策表；任一项冲突或无效则整条拒绝。需求 `preconditions` 是业务前置状态，不进入开发阻塞；开发外部依赖走 `external_dependencies`，上线条件走 `launch_conditions`。角色行为约定来自 `modules/requirements/ideaflow/role_docs/*.md`，运行时显式加载并记录版本哈希，不得只放文件不接入模型提示。
- **入口 2 规格选择框**：浏览器 `input[type=file]` 可能受环境限制打不开；弹窗里的规格文本框可直接粘贴 JSON/Markdown，保留此兜底。
- **生成产物不放仓库根**：运行产物落在 `output/`、`modules/*/runs/` 或目标项目目录，不要把工作区/运行产物写进 `cases/` 与契约目录。
- **未知事项写下来**：发现未修的已知限制更新 `docs/KNOWN_ISSUES.md`；对外行为与验收口径变更同步 `docs/testing_policy.md`。

## 代码风格

- Python 标准库优先，保持现有模块命名与结构，不在已有引擎旁再建一套重复实现。
- 注释只解释“为什么”，不复述代码；文件按领域含义命名。
- 平台相关逻辑（路径、进程、编码）必须做运行时守卫并在 Windows 实测。
