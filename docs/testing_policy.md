# IdeaFlow 测试考纲 v1（`testing_policy`）

> 版本：v2 ｜ 冻结时间：2026-12-12 ｜ 负责人：成员 6（统一测试裁判）
> 机器可读版本：`docs/testing_policy.json`（由 `contracts/v2/testing-policy.schema.json` 校验）
> 变更规则：任何修改必须走成员 6 审批、版本号 +1，并通知成员 3/4/1。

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
- `G2`/打 ZIP 与跨产品形态（Web/GUI）验收顺延，不在 v1 强制范围。
- 代码行覆盖率暂不作为硬门槛；以 **ACC 覆盖 + 场景覆盖** 为准。

## 9. v2 变更说明

相对 v1，v2 只收紧、不放宽：

- 入口覆盖从“集成测试覆盖入口”改为 **external 用例真实执行入口并断言输出**，
  防止 integration 标签、`--help`、`-c` 或普通参数冒充；
- 全部检查结束后复核 `src/`、`tests/`、契约与锁文件，执行期间被修改判失败（`integrity`）；
- 首次自修前用 `scripts/freeze_baseline.py` 在工程外冻结基线，并禁止覆盖旧版本。

兼容性：v2 下，只有“入口仅靠 integration 测试证明”的工程会被拒绝；成员 3 的
`calculator-auto` 与 `wordcount-auto` 均已通过。v1 基线不能直接复用，需要重新冻结。
