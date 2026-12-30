# 当前限制与待办

> 说明：本文件持续记录当前尚未解决的已知限制与已关闭的历史问题。可观测框架说明见 `docs/OBSERVABILITY.md`。

## 服务型 Web 质量探针的边界

- AST 检查覆盖常见标准库导入、别名和显式继承顺序。动态导入、运行时替换和跨文件生成的类仍需双连接实测。关闭持久连接的服务由 HTTP/1.0 预连接探针验证。
- HTTP 契约只读派生，工作区路径字面量只能佐证冻结请求。查询变异目前仅对 GET 执行，不自动创建业务种子或推测登录凭据。缺少类型、合法样本、所需权限或种子时记录阻塞。没有声明查询参数时标记不适用。
- 浏览器只观察用例执行和收尾等待窗口内的请求。长轮询需结合实际业务设置等待窗口。文本证据脱敏不覆盖截图中的可见内容，验收请使用测试账号和合成数据。

## 仍未解决

| 限制 | 现状 | 归属 |
| --- | --- | --- |
| 域包并发范围 | Greenfield 的工作台自动生成路径使用 OCC。独立 Agentic CLI 仍按工作区锁串行执行。并发批次发布前检查工作区，外部变化会中止批次，需要重新派发。逐文件替换支持进程内异常回滚，尚不保证断电时跨文件原子提交。 | 执行引擎 |
| Agentic 自动验收映射 | AST 只识别静态声明的 unittest 测试，动态生成的方法需另行提供可追溯的测试。服务健康与首页检查不能推导业务交互，浏览器场景需提供明确的 web.checks 和可用驱动。 | 成员 4 |
| 8012 CLI 网络与认证 | 旧事件没有流状态，不能据超时判断模型生成过慢。新失败摘要记录耗时、stdin、输出字节数、最近事件及重连次数，不记录原文。持续重连跨 30 秒后再次收到重连事件或 AGY 资格检查 EOF，按配置退避重试；明确的套接字拒绝、认证失败及额度不足不重试。请在允许联网且已登录的启动环境复验九模块画像，失败时保留人工门。 | 成员 4 |
| 无命令的任务仍要等 AI 回报完成 | 执行器已接入：`cmd:` 走真实命令，`codegen:<model>` 走 T-19 生成，其余记 `manual`；测试任务已能带命令，但只有单文件 Python 有默认命令（`py_compile`），其他技术栈仍 `unverified` | 成员 3/4 |
| 工程恢复范围（M1–M3） | 8012 从工程会话或检查点重建实例，保留人工门。运行中异常中断标记为 `interrupted`。切换会协调已绑定的 8011 任务暂停，回退只恢复需求运行引用，不回放 8011 内存线程或撤销历史讨论。回退默认暂停，冻结前回退重新分配 T-ACC 作用域。旧工作区不会自动导入。 | 成员 4 |
| 网页跳过提示与后端将 skipped 视为依赖满足的行为不一致 | 仍未对齐口径 | 成员 4/5 |
| 未验证真实模型的拆解质量和跨产品通用性 | 已用真实模型跑通校园二手书与高校教务管理系统 v2（10 模块 / 98 ACC 全栈 Web），仍需继续扩充更多异构领域案例 | 全员 |
| 需求基线闭环目前主要用离线 Mock 回归验收 | `baseline` / `critique`（当前稿审查）/ `revise_draft` / `verify_fix` 契约与门禁已生效；真实模型输出不合格会重试或按预算停止，跨产品效果仍需实测 | 成员 2 |
| 真实浏览器依赖需显式安装 | Web 适配器已接入生成/装配/自检/T-ACC/返修，`scripts/browser_driver.py` 使用 Playwright 执行真实页面动作，优先内置 Chromium，缺失时回退本机 Chrome/Edge；未安装 `playwright` 或没有可用浏览器时浏览器检查明确返回 `blocked`（不会退回 HTTP 判通过）。初始化：`python -m pip install playwright`，按需 `python -m playwright install chromium` | 成员 3/6 |
| 需求→规格→Web 生成的整链真实模型验证仍有限 | 需求规格阶段已冻结 `app_type`，已用真实模型（Codex + CodeBuddy CLI）完整跑通「入口 1 想法 → 讨论 → 规格冻结 → 计划 → 10 模块编码与 621 条单测 → T-ACC 100/100 → 最终语义评审 → 交付确认 → 交付后返修 → 真机浏览器实测」全栈 Web 闭环（高校教务管理系统 v2）；更多非教务类复杂 Web 场景仍可持续补测 | 成员 2/3 |
| 接口契约仍可能退回泛化 `handleNN(payload)` | 验收已改为继承冻结需求；接口数据字段/错误语义/入口动作级契约尚未强制冻结，接口不兼容可能到集成或 T-ACC 才暴露 | 成员 3 |
| 真实 T-ACC 返修遇到 `CLI_BAD_JSON` 时依赖有限重试 | `cli_provider` 已保留原始输出并在重试时反馈“必须是 JSON 对象”，`tacc_repair` 记录原始输出证据并做有限重试；跨模型/多轮复杂修复仍需真实样本验证 | 成员 3 |
| 交接视图尚未被执行侧消费 | 规格导出已生成带来源版本/哈希的 `handoff.global.json` 与 `handoff.modules.json`，并支持核对；但 orchestrator 的任务上下文、`plan_adapter`、`project_review`/`final_review` 仍读取 `spec.json` 全文，尚未接入模块视图，因此 final_review 上下文截断问题未由本轮解决，需执行组在 `stage_context.py`、`project_review.py` 等接入 | 成员 3 |
| 规格级设计缺陷的自动补齐仍有限 | 草案阶段已支持缺 `design`、接口、共享资源、依赖或交付路径时的定向补齐、有限预算与失败上下文保存；规格自审查发现设计缺口时会生成 `design_repair_tasks` 并以 `design_pending` 状态停止，尚未自动重写规格级设计。本轮只做离线/回放回归，未重新运行真实模型全流程。 | 成员 2 |
| 测试基线审批硬编码「成员 6」 | `scripts/tacc/baseline.py`、`modules/orchestrator/python/agent.py`、`t_acc_pipeline.py` 与 `app.js` 仍硬编码 `human:成员6` 及「请由成员 6 审批」文案；后续面向非本组用户需改为配置化审批人白名单（如 `IDEAFLOW_APPROVER_IDS` 或任意持有效服务端审批凭据的 `human:<审批人>`，向后兼容 `human:成员6`）并产品化前后端文案。 | 成员 4/5/6 |
| `T-ACC` 覆盖率缺失（`COVERAGE_INCOMPLETE`）误归类为环境故障 | 退出码 3 触发 `t_acc_internal_error`（文案提示“T-ACC 环境或裁判故障”），当实际原因为单测缺少 `boundary` 等用例（`COVERAGE_INCOMPLETE`）时提示具有误导性，后续需与真实环境故障区分并引导补齐单测。 | 成员 4/6 |
| 讨论中业务变更的真实模型效果 | 队列、去重、过期绑定、阶段边界接线与原子候选已落地；人工输入区分明确变更/问题/普通建议，先保存原文并生成绑定来源版本/哈希/序号的修改预览，待人工确认、补充或撤回后才提交候选基线；确认不等于独立复核通过或发布，仍需既有复核与门禁。请求状态覆盖已收到、生成预览中、待确认、候选待复核、已落实、需补充、处理受阻、已撤回；确认前相关内容变化会重新核对/生成预览。修订按问题保存合法候选并只补缺失项；验收结构检查保留稳定 ACC ID，语义变化交由独立复核，无依据删除与硬约束冲突继续阻断；删除了词语/数字相似度直接裁决冲突的分支。等待修改预览确认时任务进入 `awaiting_human`（不记为门禁失败、不进入快照/规格并释放执行线程），确认、补充或撤回后自动复用唯一恢复任务或从磁盘检查点恢复，不重置预算、不重复应用；确认必须携带预览编号、来源版本与哈希。初稿明确要求不再自动追加不完整空壳条目，改为保存原话覆盖待办并做语义定向分析（关联已有条目或生成完整条目）；恢复按来源分流，只有原始批次缺陷才进入批次重生成，程序补充条目与人工变更条目不做批次索引强校验，旧 `sources=explicit:idea` 保持兼容；确认预览恢复先在候选副本应用成功，再处理不完整条目与发布门禁。离线回归覆盖等待/自动恢复/重启后从磁盘恢复、覆盖待办分析、来源分流与原始批次损坏识别、确认预览候选应用/复核与内部失败持久化、两种业务预览确认、撤回、补充、过期预览、格式失败阻断、批次缺项恢复、验收改写复核、拒绝无依据删除及重复/恢复幂等；真实模型下的跨领域效果仍需补测 | 成员 2 |

## 已解决（2026-12-28 入口 1 全链路与交付后返修实测收口）

| 原问题 | 修复现状 | 证据 |
| --- | --- | --- |
| 长篇需求提交 `/api/generate` 受 1200 字硬上限拦截；讨论发布门禁误降级已落地的 `interaction`/`start` | `MAX_IDEA` 提升至 12000 字；`_delivery_value_grounded` 按 `app_type` token 与空白归一化子串校验接地 | `modules/requirements/ideaflow/server.py`、`baseline.py`；`modules/requirements/tests/test_web.py`、`test_no_keyword_decision.py` |
| 纯前端静态资源目录模块（`write_paths: ["web/"]`）缺接口报 `MISSING_INTERFACES`；多页面 `web/*.html` 等声明产物被 `scaffold_check` 误判未登记 | `scaffold_contract` 自动展开目录型前端资源；`delivery_files` 读取 `deliverables.pages/assets/required` 并支持目录前缀匹配 | `modules/orchestrator/python/scaffold_contract.py`、`delivery_files.py`；`tests/test_scaffold_contract.py` |
| 确定性评审误报 `pathlib.Path`/领域伪类型注解与同源单测跨模块 import 域类型；621 条单测验证 60s 硬超时 | `_annotation_compatible` 与 `_test_quality` 放行合法类型兼容与同源域类型导入；`verify_agentic_delivery` 默认超时调至 180s | `modules/orchestrator/python/codegen.py`、`review_gate.py`、`agentic_executor.py`；`tests/test_closed_loop_gaps.py`、`test_style_and_review.py` |
| `FR-R*` 返修缺 `round` 崩溃且失败不可重试；大图上下文截断致 `manual_required`（0 阻断/全覆盖/0 异常）死锁交付确认 | `_record_module_repair` 与 `_human_op` 支持 `FR-R*` 重试；`delivery_gate()` 仅在 `blocking==0`、`errors==[]`、全 ACC 覆盖且 `web_quality` 未失败时放行签收 | `modules/orchestrator/python/agent.py`；`tests/test_project_review.py` |
| 手动返修 `_reopen_tasks` 未透传 `summary` 到 `change_context`、完成后未刷新 G1 清单哈希；CLI 零退出码报 `429 额度已用尽` 或无改动假绿 | `_reopen_tasks` 写入 `change_context`；已存在 `manifest.json` 时自动刷新 G1；`agentic_executor` 拦截 0 退出码额度耗尽（`CLI_AUTH_REQUIRED`）与返修零改动（`NO_EFFECTIVE_CHANGE`） | `modules/orchestrator/python/agent.py`、`agentic_executor.py`；`tests/test_agentic_executor.py` |

## 已解决（2026-12-26 P0 验收前稳定性收口）

| 原问题 | 修复现状 | 证据 |
| --- | --- | --- |
| 交付页 `final_review.status == manual_required`（`blocking == 0`）禁灰无指引 | 保持 `delivery_gate()` 原始防篡改门禁零变更，前端交付页新增「人工复核指引卡」（展示异常摘要、跳转「验收证据」查看报告、一键重新运行最终评审与退回/返修指引）；受控人工复核签收排入验收后 P1-0 | `modules/visualization/web/app.js`；`tests/test_visualization.py` |
| `review_defects_pending` 状态下全屏 `#overlay` 遮挡背后按钮 | 精确豁免 `stopReason === "review_defects_pending"`，降级为页内非阻断修订横幅，其余 `error` 状态仍保持全屏遮罩 | `modules/visualization/web/app.js`；`tests/test_visualization.py` |
| 切换工程偶发 `/api/progress` `409 CHANGE_WRITER_ACTIVE` 抖动与 `#projectSel` 失败不回正 | 切换期间禁启新轮询 + 起止双递增 `workspaceGeneration` + 仅本地切换静默 409、外部冲突有界重试 3 次并同步；`#projectSel.value` 移出 `dataset.sig` 缓存块确保失败立即回正 | `modules/visualization/web/app.js`；`tests/test_visualization.py` |
| `ui_polish` CSS 括号校验误判字符串花括号；最终评审纯 CSS 返修存在越权修改后端 `app.py` 风险 | `_css_braces_balanced` 改为词法跳过字符串/转义/注释；`_schedule_final_review_repair` 对纯 CSS 分组实施「分组级 `before_group`/`after_group` 白名单校验 + 提交前批次全量校验」双层硬隔离，非 Agentic 路径默认转人工 | `modules/orchestrator/python/ui_polish.py`、`agent.py`；`tests/test_ui_polish.py`、`tests/test_project_review.py` |

## 已解决（2026-11-26 复核）

| 原限制 | 现状 | 证据 |
| --- | --- | --- |
| 上下游模块尚未集成，需求和可视化模块为协作占位 | 已打通：想法 → 讨论 → 规格 → 计划 → 编排 → 交付，真实模型全程跑通 | `tests/test_integration.py`、`tests/test_workbench_entry.py` |
| resource 边参与阻塞调度 | 已修：`resource` 边不参与分层与调度 | `agent.py` 的 `planned_edges`/`topo_layers`；`tests/test_scheduling.py` |
| 原型 normalize_tasks 丢弃描述、估时、规格引用 | 已修：描述、`estimate_days`、`requirement_refs`、`design_refs`、`write_paths` 均保留并透传 | `entry.py` 的 `normalize_tasks`；`tests/test_api_gaps.py` 的来源断言 |

## 编码执行器（T-19，2026-12-01 接入）

| 限制 | 现状 | 归属 |
| --- | --- | --- |
| 生成不等于验证 | code 任务证据是 `codegen:<model>`，仍判 `unverified`；`passed` 由测试任务给出：规格模块验收项写 `cmd: ...` 会移到 `T{n}T` 执行，没写命令时默认跑 `python -m py_compile <产物>` | 成员 6 |
| 模型规划会改写验收文案 | LLM 规划模式下模型会把 `cmd:` 那行改写（加"全部通过"之类），跑不通；因此测试命令只取规格原文，不取任务文案 | 成员 4/6 |
| 只支持单文件 Python | `write_paths` 是唯一 `.py` 或唯一目录时生成（目录落在 `<目录>/<任务号>.py`）；多个 `.py`、非 Python 产物不生成、退回 `manual`，不判失败；多文件、装依赖、改已有文件都不做 | 成员 6 |
| 生成质量取决于验收项 | 验收项写"整数四则运算"时生成整除实现，300 题只过 144/300；写明小数与实数除法后 300/300 | 成员 4/6 |
| 未做代码评审门 | 生成结果直接落盘，没有"生成 → 评审 → 通过"的分支；`T{n}R` 评审任务目前仍是人工证据 | 成员 3/4 |
| 无 key 时静默降级 | 没配 `AI_API_KEY` 时 `IDE_FLOW_CODEGEN` 默认关闭，任务退回 `manual` 证据；显式 `IDE_FLOW_CODEGEN=1` 则失败留 `CODEGEN_FAILED` 证据 | 成员 6 |

## 执行侧已知问题（2026-11-30 复核）

| 问题 | 影响 | 归属 | 状态 |
| --- | --- | --- | --- |
| Windows 下“命令不存在”识别失败：`cmd` 输出 GBK 中文，执行器按 UTF-8 解码成乱码，`missing_command` 匹配不到，`exit_code` 保留 1 而不是 -1 | `tests/test_observability.py::test_missing_command_records_minus_one` 在本机红、Linux CI 绿；“未能执行”与“执行失败”混用 | 成员 3 | **已修（2026-12-17）**：`_decode_output` 按 UTF-8 → 本地编码（GBK）回退解码 |
| `manual` 成功证据写 `exit_code=0`，但判定为 `unverified`、覆盖率不计 | 磁盘文件与判定矛盾，第三方读 `evidence.json` 会误判为真跑成功 | 成员 3 | **已修**：`_manual_evidence` 固定 `exit_code=-1`，`test_manual_evidence_is_unverified` 覆盖 |
| 超时路径没有测试：`EXEC_TIMEOUT` 硬编码 30s，无法在测试里缩短 | 超时分支（记 -1 与 TIMEOUT）没被验证过 | 成员 3 | **部分修复（2026-12-17）**：`_run_command_capture` 支持传入 timeout；测试可直接调 `agent._run_command_capture(..., timeout=0.8)` 验证超时分支；`EXEC_TIMEOUT` 仍由环境变量覆盖 |
| 命令输出的中文在 Windows 上乱码：执行器按 UTF-8 解码 `cmd` 的 GBK 输出，`stdout_tail` 里的中文变成替换字符 | 证据可读性差，演示时输出摘要看不懂；与“命令不存在识别失败”同源 | 成员 3 | **已修（2026-12-17）**：捕获字节流后先 UTF-8、失败回退本地编码，`test_gbk_command_output_decoded` 覆盖 |
| 超时只杀 shell，子进程继续跑：`EXEC_TIMEOUT=30s`，但 `shell=True` 下只结束 cmd，子进程跑满 40s 才结束，实测 `duration_ms=40178` | 超时后仍可能继续写文件、占用资源，证据里的耗时与阈值不一致 | 成员 3 | **已修（2026-12-17）**：POSIX 用独立会话杀进程组，Windows 用 `taskkill /T /F` 结束进程树，`test_command_timeout_kills_child_tree` 覆盖 |
| 命令任务失败后没有重试入口：`human_op` 只接受 approve / reject / skip，自动重试只对 AI 回报失败生效（`MAX_RETRY=2`） | 失败的命令任务只能人工放行或跳过，想重跑只能走 change reopen | 成员 3 | 记录（P2），需产品确认是否需要 retry |
| 回放非整数 `seq` 返回 `SEQ_OUT_OF_RANGE` | 语义应为参数非法，不影响功能 | 成员 3 | 记录（P2） |

## 2026-12-18 需求约束—审查—返修闭环

| 项目 | 现状 | 归属 |
| --- | --- | --- |
| 编码/返修上下文 | 新增 `stage_context.py`，统一解析冻结需求正文、验收、设计决定、交付契约、依赖和冻结测试哈希；缺少上游正文时在模型调用前拒绝 | 成员 3 |
| 模块审查分派与行为检查 | `review_gate.py` 按语言分派：HTML/JS/CSS 走资产校验不进入 Python AST；Python 结构检查与行为测试/验收证据分开记录，行为失败阻止通过 | 成员 3 |
| 接口签名契约 | `codegen.validate_module_source` 校验参数名、种类、默认值、声明类型、返回类型和同步/异步；仅契约未声明类型时允许实现补充类型 | 成员 3 |
| 最终语义评审闭环 | 最终评审 `issues_found` 自动生成 `FR-R*` 返修任务，按 finding 文件映射模块/入口，复用模块/资产/集成返修并重新执行 T-ACC 与最终评审，最多 2 轮 | 成员 3/6 |
| 静态单文件 Web | 需求基线冻结 `delivery_contract`（交互形态、交付方式、入口、离线、后端/网络限制、必需产物）；静态单文件 Web 生成单 HTML 模块，`StaticWebAdapter` 以 `file://` 做 page/browser 验收，不强制后端或独立 JS/CSS | 成员 2/3 |
| 受控生成回退 | 存在 `scaffold_contract.json` 时找不到模块/契约非法必须拒绝；只有完全无骨架的历史独立任务保留旧单文件路径 | 成员 3 |
| 标准规格兼容 | `project_adapters` 历史兼容要求完整正文哈希匹配可信标准文件；重算哈希的新版本失去旧兼容 | 成员 3 |
| 真实模型端到端 | 本轮补齐了静态 Web 机制测试与离线回归，CLI / 单文件离线 Web / 服务型 Web 三类真实模型长跑仍需按有限预算补测 | 全员 |
| 恢复与证据绑定 | `load_save` 恢复时重新核对规格/计划/骨架输入绑定，缺失或不匹配会清空验收证据并阻塞（`SOURCE_BINDING_MISMATCH`）；模型调用记录带 `run_id`、阶段、角色、任务与输入/输出哈希 | 成员 3 |
| 静态单文件 Web T-ACC | 静态 Web 由 `StaticWebAdapter` 以 `file://` 执行 page/browser 用例；G1 改为校验离线入口与必需产物，不再要求 HTTP 启动与 Python 入口套壳 | 成员 3/6 |
| 交付契约边界调整后的真实运行 | CLI 真实需求→规格→计划→画像→8 模块生成→单测→装配全部跑通，T-ACC 第 1 次仅 1 条错误文案不匹配（要求含「除数不能为零」，实现为「非法表达式或除数为零」）；自动返修定位到 `MOD-M-01` 改写后破坏单测/示例自检，达到返修上限停止。静态单文件 Web 真实运行已生成并装配 `index.html`，画像把中文按钮文案当 CSS 选择器导致浏览器点击超时；现已增加 CSS 选择器校验与提示。服务型 Web 13 模块画像 3 次生成均在「单元测试预期与 ACC 错配」失败，尚未进入编码。以上均保留原始输出/失败 attempt 证据，未用 mock 冒充通过 | 全员 |
