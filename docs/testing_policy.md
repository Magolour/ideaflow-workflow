# IdeaFlow 测试考纲 v1（`testing_policy`）

> 版本：v2 ｜ 冻结时间：2026-12-12 ｜ 负责人：成员 6（统一测试裁判）
> 机器可读版本：`docs/testing_policy.json`（由 `contracts/v2/testing-policy.schema.json` 校验）
> 变更规则：任何修改必须走成员 6 审批、版本号 +1，并通知成员 3/4/1。

## 服务型 Web 的可选质量策略 v2

工程外调用方在冻结和验收时传入 `--policy-version v2 --capability web_service`，或在编排入口指定 `web_quality_policy="v2"`。版本与能力随可信基线继承。旧基线默认使用 legacy。CLI、静态 Web 和 legacy 保留原八项必过检查。

服务型 Web 的 v2 验收还要求 `web_quality` 通过。它检查最终入口的 HTTPServer 绑定、双连接并发、已声明的查询参数和真实浏览器请求。每次尝试在报告同目录写入 `web_quality.json`，报告引用其 SHA256。恢复和交付复查第九项、尝试编号、基线哈希与证据文件。语义评审不能覆盖确定性失败。

浏览器用例可在 `execution` 中声明布尔开关 `fail_on_network_error`、`fail_on_request_failed`，非负整数 `wait_for_requests_ms` 和精确的 `expected_network_errors` 数组。v2 强制开启两项失败检查。预期错误按同源、方法、路径（含查询串）和状态码匹配，默认仅忽略同源 `GET /favicon.ico 404`。错误裁定使用全部事件，证据每类最多保留 20 条并附总数。

退出码 1 表示产品行为失败，2 表示输入或策略冲突，3 表示环境或证据不足。缺少真实浏览器、使用替身、探针受阻或未得出结论均不能签收。

## 1. 这份考纲管什么

它管“生成出来的软件怎么算通过”，不管“业务代码怎么写”。成员 3 按它生成单测与集成测试，成员 4 按它执行 T-ACC，成员 6 按它判通过或退回，成员 1 按它签收。

原则：**建的人不验，验的人不建；代码和测试不能由同一方自证。**

## 2. 核心验收项（core ACC）

- 以规格 `spec.json` 的 `acceptance[].id` 为准（如 `ACC-01`）。
- 全部 `ACC` 都是必需项，由 `spec.acceptance[].id` 决定；不允许在 policy 里写死具体编号。
- `core_selection: "all"` 表示全部 ACC 都是核心；`"explicit"` 时 `core_acceptance_ids` 必须非空，且必须是规格 ACC 的子集，否则判输入错误。
- 缺任何一条 ACC 的用例，直接判失败，不允许用其他 ACC 的用例抵扣。

## 3. 用例质量标准

每条核心 ACC 至少包含三类用例：

| 类别 | 要求 |
|---|---|
| `normal` | 一条正常路径，断言业务结果（输出值、状态、响应字段） |
| `boundary` | 一条边界值（空值、极值、精度、长度、临界条件） |
| `error` | 一条异常路径（非法输入、缺参数、除零、超时），断言明确错误 |

以下情况一律判失败：

- 空断言，或只断言 `exit_code == 0`；
- 恒真断言（如 `assert True`、`assert result is not None` 而无具体值）；
- 同一用例重复执行多次充数；
- 跳过必需测试、零用例、超时；
- 预期结果没有来源（规格、已批准样例或独立参考实现）。

## 3.1 单测与集成测试底线

这两条是成员 3 必须满足的“测试判据”，不是建议：

**单测底线**

- 每个模块必须有 `test_file`，且文件真实存在、能被框架收集。
- 模块对外导出的每个函数/类，至少覆盖 normal、boundary、error 三类；确实不适用的，必须在 case 映射里写明理由。
- 允许带理由的豁免，但豁免记录必须进入报告，不能静默跳过。

**集成测试底线**

- `assembly.integration_test_file` 必须存在，并覆盖入口调用链。
- 必须覆盖 `assembly.must_import_modules` 里的全部模块；缺一个模块判失败。
- 入口只 import 不调用、或重写核心逻辑，由 AST 防套壳检查判失败。
- 入口覆盖以 **external 行为用例**为准：必须真实执行入口命令并断言输出；
  `integration` 标签、`--help`、`-c` 命令和普通参数都不能替代。
- 同样允许带理由的豁免，但必须记录并进入报告。

## 4. 执行规则

- 纯 Python 工程默认 `unittest`，允许 `pytest`；禁止退化成 `py_compile`。
- 测试命令必须写进 `scaffold_contract.testing.unit_command` 与 `integration_command`。
- 单条用例超时、总时长超时都算失败。
- 测试输出与证据要落盘，报告引用路径和哈希。
- 同一产物重试必须使用新的 `attempt_id`，不覆盖旧报告；attempt 目录必须独占创建，禁止并发共用。
- 计数口径：`max_top_level_cases` 统计顶层 case；`max_samples` 统计批量 case 内部样本（例如 400 题）。
- 执行环境归属、锁文件与清理规则见 `docs/TACC_ENVIRONMENT.md`（v0.4 已实现；锁文件规则仍待成员 3 确认）。

## 5. 测试基线保护（防放水）

- 首次自修前用 `scripts/freeze_baseline.py` 冻结测试文件、测试发现配置、case 数据和本考纲，
  基线放在工程目录外；契约本身用 revision/approval 链保护，不整体当成不可变文件。
- 自修只允许改业务代码，不允许删改断言、跳过测试或改测试配置来“变绿”。
- 确需修改测试，必须提交新的基线版本，由成员 6 审批并记录理由。
- 基线状态与哈希写入验收报告（`baseline_ref`）；未冻结或基线不一致时，T-ACC 不能判 `passed`。
- 全部检查结束后还要复核 `src/`、`tests/`、契约与锁文件，执行期间被修改直接判失败（`integrity`）。

## 6. ACC → 用例映射

映射文件固定为 `tests/t_acc_cases.json`，格式见 `contracts/v2/test-case.schema.json`。每个 case 至少记录：

```json
{
  "case_id": "CASE-ACC-04-ERROR-01",
  "acceptance_ids": ["ACC-04"],
  "category": "error",
  "level": "unit",
  "framework": "unittest",
  "test_ref": "tests.test_calculator.TestCalculator.test_division_by_zero",
  "expected": {"exception": "ZeroDivisionError", "stderr": "error: division by zero", "exit_code": 1},
  "oracle_ref": "spec.json#ACC-04",
  "timeout_seconds": 30
}
```

- 默认框架 `unittest`，`test_ref` 用 `package.module.Class.test_method`；pytest 用 `tests/test_x.py::test_name`。
- `expected` 必须结构化，至少包含输出、异常、退出码、JSON 字段或状态之一，不能是自由文本。
- 每个核心 ACC 至少 normal、boundary、error 各一条；生成器遇到模糊验收项时必须报“验收定义缺口”，不能自己编一个预期结果。
- Web 项目复用同一映射文件，通过 `executor` 区分 `cli`（默认）/`http`/`page`/`browser`：HTTP 用例断言状态码与 JSON 字段，页面用例断言 HTML 内容，浏览器用例在 `execution.steps` 里执行真实页面动作并包含观察性断言；浏览器驱动不可用时判 `blocked`（报告为 error 类别，不计通过、不退回 HTTP 代替）。所有 case 统一记录 `source_ref` 与 `source_hash` 绑定冻结验收来源。

### Agentic 路线

装配按骨架的 Python 测试文件发现真实的 `unittest.TestCase` 方法。例如 `test_acc_01_boundary_empty` 对应 ACC-01 的 boundary 场景。模块只有一个明确的验收归属时可以省略编号。未标分类的测试按唯一适用类别或 normal 处理。归属不明确的测试仅参与冒烟，不能复制同一方法补齐多类覆盖。

`artifacts/agentic_delivery.json` 只记录前置冒烟。正式验收沿用冻结基线与 `run_t_acc.py`。硬门 3 复核工作区、政策、基线、独立验收报告和最终评审报告的哈希，全部通过才允许人工确认。HTTP 和首页检查只证明相应的服务行为，不能替代浏览器交互证据。

## 7. 报告与失败分类

唯一报告：`acceptance_report.json`，字段见 `contracts/v2/acceptance-report.schema.json`。

退出码：

| 码 | 含义 | 谁处理 |
|---|---|---|
| 0 | 全部必需检查通过 | 交付门 |
| 1 | 行为、覆盖、集成或完整性失败 | 成员 3 返修 |
| 2 | 契约无效、输入缺失、验收定义不足 | 成员 2/3 补齐 |
| 3 | 环境、依赖或裁判内部故障 | 成员 4/6 处理，不返修业务代码 |

失败分类：`behavior / coverage / integration / contract / environment`，每条失败写清目标、期望、实际、是否可自动重试。

输入错误（退出码 2）在报告路径可安全写入时也要产结构化报告，便于成员 4 展示与派发；路径不可写或 attempt 冲突时只返回 stderr 和退出码。

## 8. 本周适用范围

- 本周先用计算器标杆样本跑通：6 条 CLI、400 题、`isfinite`、单测与集成测试。
- 生成的 Web 项目（Python 标准库 HTTP 后端 + HTML/CSS/JS 前端）已纳入 T-ACC：服务由适配器在隔离运行目录启动，执行 HTTP/页面/真实浏览器用例并保存日志、截图与控制台证据；`G2`/打 ZIP 与 GUI/移动端等形态仍不在本轮范围。
- 代码行覆盖率暂不作为硬门槛；以 **ACC 覆盖 + 场景覆盖** 为准。

## 9. v2 变更说明

相对 v1，v2 只收紧、不放宽：

- 入口覆盖从“集成测试覆盖入口”改为 **external 用例真实执行入口并断言输出**，
  防止 integration 标签、`--help`、`-c` 或普通参数冒充；
- 全部检查结束后复核 `src/`、`tests/`、契约与锁文件，执行期间被修改判失败（`integrity`）；
- 首次自修前用 `scripts/freeze_baseline.py` 在工程外冻结基线，并禁止覆盖旧版本。

兼容性：v2 下，只有“入口仅靠 integration 测试证明”的工程会被拒绝；成员 3 的
`calculator-auto` 与 `wordcount-auto` 均已通过。v1 基线不能直接复用，需要重新冻结。

## 10. v3 补充（2026-12-18）

- 需求基线冻结 `delivery_contract`：交互形态、交付方式、入口、离线/后端/网络限制、必需产物和来源；规格、画像、编码与装配不得重新决定交付方式。
- 能力边界：Python CLI；Python HTTP 后端 + HTML/CSS/JS 服务型 Web；静态单文件/离线 Web（无需后端，以 `file://` 做真实浏览器验收）。其他类型在画像前明确拒绝。
- 交付契约冻结后严格读取：`gui/library/mobile` 等未支持类型保留原始意图并返回不支持，不改写为 CLI；布尔与枚举不做字符串强转；`reviewed_default` 必须绑定当前基线版本、哈希、审查角色与逐项默认决定来源；离线服务、多文件离线静态页与单文件 `file://` 分别判定，不因“离线”强制单文件或禁止本机服务。
- 验收类别适用性：验收可按正常/边界/错误声明适用类别与依据；单测、外部用例、Web 检查和覆盖统计只要求适用类别，不适用类别必须有理由，不得用重复用例凑覆盖。
- 受控运行存在 `scaffold_contract.json` 时，编码任务必须匹配骨架模块；找不到模块或契约非法直接拒绝，不退回旧单文件路径。
- 模块审查保留结构检查，并按语言分派：HTML/CSS/JS 走资产检查，不进入 Python AST；Python 模块除风格/签名/依赖检查外，还要有冻结测试或验收行为证据。
- 最终语义评审的 blocking finding 必须进入返修调度；修复后重新执行 T-ACC 与最终评审，旧证据失效。返修禁止修改冻结测试、需求和验收预期。
- 编码与返修上下文由 `stage_context` 统一解析冻结需求正文、验收、设计决定、约束、非目标、未采纳方案、交付契约、依赖与冻结测试哈希；新规格缺必要来源时在模型调用前拒绝；入口导入/计划生成同样在调用模型前校验冻结交付契约。
- 静态 Web 的 T-ACC：适配器以 `file://` 启动静态会话并执行 page/browser 用例，G1 校验入口、离线约束与必需产物，不使用 HTTP 健康检查或 Python 入口套壳检查；不含 Python 入口时仍要求真实浏览器页面行为用例。
- 恢复与证据绑定：存档恢复时重新计算规格/计划/骨架输入绑定，缺少或不匹配则清空验收证据、置阻塞并记录 `source_binding_blocked`，不默认已验证；模型调用以 `run_id`、调用编号、阶段、角色、任务、输入/输出哈希和耗时入账；前端按 `run_id` 清空旧事件并按 `seq` 去重。
- 模型 Provider 不可用（认证、余额、未配置、预算耗尽）停止派发并进入人工门，不按产品代码缺陷反复返修；浏览器或环境阻塞不触发业务代码返修。
- CLI 执行映射可从冻结验收确定性生成（`argv`/stdin、stdout/stderr/退出码/包含/非空/非零断言），画像不得改写输入或预期；空字符串参数保留 `""` 语义，不能用空白替代。单文件静态 Web 的浏览器步骤必须使用 CSS 选择器，不得把中文按钮文案直接写成 selector；T-ACC 静态分支不要求 Python 入口导入检查与 HTTP 服务。
- 真实模型画像校验反馈最多进行 2 次定向重试；重试仍失败时保留失败原因并停止该阶段，不静默放宽验收或改写冻结需求。

### 已知的真实链路限制（2026-12-18 实测）

- CLI 真实模型链路可完成生成、单测与装配，但 T-ACC 返修定位在真实多模块工程上仍可能选错模块并破坏自检；当前会停止并保留失败 attempt，需继续改进失败定位。
- 静态 Web 真实模型画像仍会产出无效浏览器步骤/选择器；校验会拒绝并要求重试，3 次仍失败时报告阻塞，不进入编码。
- 服务型 Web 多模块（13 模块/32 任务）画像单测预期与 ACC 映射仍可能错配；严格校验拒绝后重试 2 次仍失败会停止，需更小范围或更强的定向画像补全。

### v2.2.3 增量升版与封存

- 生产升版需由独立复审角色明确批准，逐项检查值必须为布尔真。离线结果不具备生产授权。审批时校验草案正文、规格来源、骨架和计划，执行时按版本重验输入。旧版单文件计划继续使用原有输入摘要。
- 缺少 jsonschema 时停止校验并报告 SCHEMA_VALIDATOR_MISSING。T-ACC 按内部错误退出，退出码为 3。
- 基线升版保留父用例原字节。候选摘要不含审批信息或自身，批准后以固定审批时间预计算文件摘要，存放在工程外的意图文件中。
- 工程内 project_files.json 的 files 只保存路径字符串。验收前在工程外生成 inventory-rK.json 和该版本的 verification_transition_intent.json。T-ACC 通过后只能写入预先确定的两份清单。恢复时分别核对两份文件，只补写仍处于转换前状态的文件。遇到未知字节、产品变化或封存摘要不符立即阻断。最终交付仍须绑定真实验收报告。

### Greenfield 域包与并发验收

- `layout_mode=package` 使用已冻结的模块范围。每个域包或资源包对应一个编码任务，保留显式依赖和骨架的共享层依赖。单任务超过 3 天须回到规格拆分。
- 工作台自动执行器只并行处理依赖已满足、所有权互斥的包。按文件内容与目录成员类型比对读写快照，受影响的读取方重新执行。冲突不收敛、工作区被外部修改或合并复验失败时拒绝发布。
- 合并副本检查已生成的源码、包导出与可用单测，最后一个模块触发装配。单测跳过、零执行、加载异常和测试改写工程均不能通过。后续 T-ACC、最终评审和交付签核仍独立执行。
- 旧版仅含通过状态的报告须同时匹配旧版摘要结构、报告哈希和工作区哈希。带新版验证输入、版本 2 输入绑定或布局标记的运行仍需完整报告。变更重跑成功后的人工复核和交付确认分别记录。
