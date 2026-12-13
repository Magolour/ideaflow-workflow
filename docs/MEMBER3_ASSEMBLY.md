# 成员 3：工程骨架、代码生成与完整集成装配

> 对应任务书：`成员3_工程骨架编码与完整集成装配_v2.6`（2026-12-11）
> 主线基线：`origin/main` @ `6c159dd`（policy v2 与完整 T-ACC 门禁已合入）
> 代码位置：`modules/orchestrator/python/`
> 四权分立：产物与返修归成员 3；工作区沙箱与执行管道归成员 4；`testing_policy v2` 与
> `scripts/run_t_acc.py` 归成员 6；最终签收归成员 1。本模块只负责“造 + 自检 + 定向返修”，
> 不给自己当裁判。

---

## 1. 这套东西解决什么问题

旧 `codegen.py` 是“单任务孤岛”：一个 code 任务生成一个互不认识的 `.py`，没有单测、
没有入口、没有装配，业务逻辑错了只能靠 `py_compile` 蒙混。成员 3 这轮把它升级成一条
标准化总装流水线：

```text
spec.vN.json
  └─ 阶段 1：编译成工程骨架契约 scaffold_contract.json + 成品清单 app_manifest.json(draft)
       └─ 阶段 2：按图纸生成兄弟模块（允许/鼓励 import 上游）+ 考纲驱动的配对单测
            └─ 阶段 3：显式自动装配（main.py + tests/test_integration.py + README.md + 填实清单）
                 └─ 自检 / 两级定向返修（单模块 ≤2-3 轮，集成级 ≤2 轮）
                      └─ 交给成员 4/6 跑 T-ACC，成员 1 签收
```

对应任务书的五个标配，全部由流水线落盘：

| 标配 | 落盘位置 | 生成者 |
| --- | --- | --- |
| 互相协作的业务源码包 | `src/<package>/*.py` | 阶段 2（模型/回放 provider）|
| 每模块配对单测 | `tests/test_<module>.py` | 阶段 2（`testgen.py`，考纲驱动）|
| 主入口 + 跨模块集成测试 | `main.py` / `tests/test_integration.py` | 阶段 3（`assembly.py`）|
| README 与依赖声明 | `README.md` / `requirements.txt` / `requirements.lock` | 阶段 3 |
| 两份契约产物 | `scaffold_contract.json` / `app_manifest.json` | 阶段 1 + 阶段 3 填实 |

---

## 2. 新增/改动的模块

| 文件 | 职责 |
| --- | --- |
| `scaffold_contract.py` | 阶段 1：`spec.json` → `scaffold_contract.json`（含 `testing`、`test_file`、`assembly`、`must_import_modules`）+ `app_manifest.json(draft)`；提供 `revision + 1` 的修订 API |
| `testgen.py` | 阶段 2：按 `testing_policy v2` 生成三类（normal/boundary/error）配对单测、静态质量门、`tests/t_acc_cases.json` ACC→用例映射 |
| `codegen.py`（改造） | 扫描工程目录里的 `scaffold_contract.json`，按图纸定位模块；新增 `{code,test_code}` 双产物协议、公开签名/允许 import 关系校验；旧单文件模式保持兼容 |
| `assembly.py` | 阶段 3：由产品画像生成主入口（真实 import + 调用 `must_import_modules`）、集成测试、README、填实 `app_manifest.json`、G1 口径 `manifest.json`；提供 AST 防套壳与自检 |
| `repair.py` | 两级定向返修：报错 → 结构化失败 → 只改业务源码/入口；测试基线冻结，禁止改断言；支持骨架修订提议 |
| `tacc_repair.py` | 阶段 C：读取成员 6 的 `acceptance_report.json`，校验哈希/状态后把可修复失败映射到白名单目标，≤2 轮返修并重跑自检与完整 T-ACC（fail-closed）|
| `scripts/freeze_baseline.py`（成员 6 工具）| T-ACC 测试基线冻结工具：审批人必填、基线必须在工程目录之外 |
| `build_project.py` | 总装驱动器：串起三阶段 + 自检 + 返修循环 + 证据落盘；支持 `--provider transcript`（离线回放）与 `--provider live`（真实模型）|

### 2.1 任务 → 模块的定位规则（`codegen.match_module`）

1. `task_id` 等于图纸模块的 `task_id`（计划里 code 任务按模块顺序编号，天然对齐）；
2. 否则用任务的 `design_refs` 对上规格模块 id（`M-01` → `MOD-M-01`）；
3. 否则用 `write_paths` 与图纸 `file_path` 求交集。

定位到模块后，`generate()` 自动切换到骨架模式：要求模型同时返回 `code` 与 `test_code`，
落盘前执行 `ast.parse`、公开导出齐全性、`allowed_imports` 白名单（只允许标准库与图纸声明的
兄弟模块）。任何一项不合格抛 `CodegenError`，**坏代码不落盘**。

### 2.2 与工作台（编排器）的接入

不用改成员 4 的 `agent.py`：编排器现有的 `_execute_codegen()` 仍然调用
`codegen.generate(task, out_dir, chat, model)`。只要工程目录里放了
`scaffold_contract.json`，同一次调用就会落两个文件（模块 + 配对单测），证据里的
`content_hash` 仍指向模块文件，与既有 `run_audit` 口径一致。

工作台体验路径（真实模型）：

```powershell
# 1) 阶段 1：把规格编译成图纸（也可以在计划前作为独立任务执行）
py -3 modules/orchestrator/python/scaffold_contract.py spec.json --out output/run-xxx --profile cases/specs/calculator.app.json

# 2) 编排器照常启动；配置 .env 后 IDE_FLOW_CODEGEN=1
cd modules/orchestrator
$env:IDE_FLOW_CODEGEN="1"
.\.venv\Scripts\python.exe python\agent.py serve --host 127.0.0.1 --port 18080 --out output/run-xxx

# 3) 灌入规格 → 计划 → 审批 → 执行；code 任务生成模块+单测
#    全部业务模块通过后，把阶段 3 作为显式装配任务执行：
py -3 modules/orchestrator/python/assembly.py --workspace output/run-xxx --spec spec.json --profile cases/specs/calculator.app.json --check
```

入口级联调已由 `tests/test_workbench_entry.py` 覆盖：两份样例规格都带自洽的
`review` 审查链，能被 `entry.parse_start`（即 `/api/start`）直接导入；生成的计划
code 任务 `T1..Tn` 与图纸模块按 `task_id`、写路径一一对齐，`codegen.match_module`
能命中。`tests/test_codegen.py::WorkbenchCodegenIntegrationTest` 则直接走
`agent._execute_task → _execute_codegen → codegen.generate`，验证同一次真实调用会
落模块 + 配对单测。

本机没有模型凭据，因此仓库里同时提供了**离线回放 provider**：把“录下来的模型回复”
当作 provider 输入，跑的是同一条流水线（阶段 1/2/3、校验、自检、返修逻辑完全一致），
用于 CI 回归与无网演示：

```powershell
py -3 modules/orchestrator/python/build_project.py `
  --spec cases/specs/calculator.spec.json `
  --profile cases/specs/calculator.app.json `
  --out build/calc --provider transcript `
  --transcript cases/specs/calculator.transcript.json
```

---

## 3. 两份契约怎么生成、怎么校验

### 3.1 `scaffold_contract.json`（阶段 1）

- 模块顺序 = 规格 `modules` 顺序，`module_id = MOD-<规格 id>`，`task_id = T<n>`；
- `file_path` 优先取规格 `write_paths` 里唯一的 `.py`（保证与计划写路径一致），
  没有则落到 `src/<package>/<module>.py`；
- `import_path` 去掉 `src/` 前缀（`src/calccore/ops.py` → `calccore.ops`），
  入口与测试统一把 `src` 加进 `sys.path`；
- `test_file` = `tests/test_<stem>.py`，重名时自动加父目录前缀，保证唯一；
- `allowed_imports` 只由规格 `depends_on` 决定，并做存在性、自依赖、环检测；
- `assembly.must_import_modules` = 全部模块；入口必须真实 import 并调用，AST 检查兜底；
- `testing` 固定纯标准库 `unittest`（拒绝 `py_compile`），`allow_test_mutation_in_heal=false`；
- 写盘前用 `contracts/v2/scaffold-contract.schema.json` 校验，不合格直接失败；
- 图纸不合理时，`revise_scaffold(reason)` 返回 `revision + 1` 的新契约并留 `revision_reason`。

### 3.2 `app_manifest.json`（阶段 1 draft → 阶段 3 verified）

- 阶段 1 只写 `draft`：产品名/类型/摘要、入口、启动命令、功能测试命令、ACC 覆盖、用户剧本；
- 阶段 3 用真实落盘文件填实 `entrypoint`、`health_check`、`dependencies`、`functional_check`；
- 自检全部通过才升级 `stage: verified`，并写 `verification`（`files_checked` /
  `anti_shell_passed` / `functional_passed` / `verified_at` / `notes`）；
- 自检失败保持 `draft` 且不写 `verification`（不会伪造通过）；
- 与 `contracts/v2/app-manifest.schema.json` 对齐，`web/service` 必须给 URL 的规则由 Schema 兜底。

---

## 4. 配对单测与 ACC 映射（`testgen.py`）

- 用例来源：产品画像里的 `modules.<M-xx>.unit_tests`（从规格验收项抽取的机器可读样例），
  每条声明 `category`、`export`、`call`、`expect` / `expect_almost` / `raises`、`acc`；
- 生成：真实断言（`assertEqual` / `assertAlmostEqual` / `assertRaises` + 错误消息），
  每个 `export` 必须有 normal/boundary/error 三类；缺类别先报 `COVERAGE_GAP`，
  只有产品画像写明理由的 `waivers` 才允许豁免（并进入映射文件）；
- 质量门：空断言、恒真断言、`skip`、只断言退出码、用例数不足、语法错误一律拒绝；
- 映射：`tests/t_acc_cases.json` 按 `contracts/v2/test-case.schema.json` 落盘，并对齐成员 6
  `scripts/tacc/runner.py` 的执行契约：unit/integration 用例 `expected` 只允许 `{"exit_code":0}`，
  external 用例必须给 `execution.command` 且 `expected` 只允许 stdout/stderr/exit_code；
- 场景覆盖：每条核心 ACC 的 normal/boundary/error 必须有**独立 test_ref**（同一测试换
  category 复用来凑场景会在生成期报 `SCENARIO_REUSED`/`COVERAGE_GAP`）；
  规格外的 ACC 编号直接报错，不允许“编预期”。

---

## 5. 两级定向返修（`repair.py`）

| 层级 | 触发 | 允许改动 | 轮次 |
| --- | --- | --- | --- |
| 单模块 | 单元测试失败（成员 4 回喂堆栈） | 仅 `module.file_path` | ≤ 2（任务书允许 2–3）|
| 集成级 | 阶段 3 自检/T-ACC 失败（回喂报告明细） | `assembly.entry_file` 或任一业务模块 | ≤ 2 |

铁律与实现：

- 返修前对 `tests/` 全量取哈希基线，返修后复核；一旦测试被改（删断言、跳过、改配置）
  抛 `TEST_MUTATION` 并拒绝提交；
- 提示词明确“测试是冻结基线，禁止修改”，只带本模块契约、当前源码、冻结单测与报错；
- 模型若认为图纸本身不合理，返回 `{"proposal": {"reason": ...}}`，流水线走
  `revise_scaffold` 把 `revision` 加 1 留痕，而不是删断言凑绿；
- 集成级返修同样做 AST 防套壳/关系校验，目标必须在白名单内，防越界写文件；
- 返修记录全部落 `repair_log.json`（层级、轮次、目标、哈希、根因）。

返修闭环演练证据：`deliverables/calculator-auto-evidence/repair-drill/`
（故意把求值模块的加减写反 → 关闭返修时失败取证 → 开启返修后单模块修复、复跑通过、清单 verified）。

### 5.1 T-ACC 失败报告 → 集成返修（阶段 C）

成员 6 的 `run_t_acc.py` 输出唯一 `acceptance_report.json` 后，成员 3 用
`modules/orchestrator/python/tacc_repair.py` 消费失败明细（不再只登记路径）：

```powershell
py -3 modules/orchestrator/python/tacc_repair.py `
  --workspace deliverables/calculator-auto `
  --report artifacts/acceptance-b/<RUN_ID>/acceptance_report.json `
  --spec cases/specs/calculator.spec.json `
  --profile cases/specs/calculator.app.json `
  --provider live `                 # 离线演练用 --provider transcript --transcript <记录>
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --baseline artifacts/acceptance-b/<RUN_ID>/BASELINE.json `
  --evidence-dir artifacts/acceptance-b/<RUN_ID>/repair --rerun-tacc
```

桥的判定顺序（fail-closed）：

1. 按 `contracts/v2/acceptance-report.schema.json` 校验报告；`status=error / exit 2/3`、
   `NOT_IMPLEMENTED`、输入错误直接停止，不送模型；
2. 校验 `subject.workspace_sha256 / manifest_sha256 / scaffold_revision`、
   `spec_ref`、`policy_ref` 与当前工程一致；`baseline_ref.status` 必须 `frozen`；
3. 只有 `behavior / integration` 失败进入返修；`contract / environment / coverage`
   以及基线类失败整体阻塞（需成员 6 改考纲/基线或成员 1 决策）；
4. 目标按报告里的 `affected_modules` / 失败文件定位，白名单 = 入口 + 骨架模块；
   集成级最多 2 轮，每轮前后比对 `tests/` 哈希，改测试直接 `TEST_MUTATION` 拒绝；
5. 每轮后重跑单测/集成/AST 自检、重写 G1 清单；返修后**必须**用新 attempt 重跑完整
   T-ACC，非 0 一律保持 `pending_tacc/failed`，不会伪报 `passed`。

演练证据：`deliverables/calculator-auto-evidence/tacc-repair-drill/`
（真实集成失败 7 条 → 1 轮定向修复 → 自检全绿 → 重跑 policy v2 完整 T-ACC 得到
`status=passed / exit=0`；失败或裁判未完成时桥只会保持 `pending_tacc/failed`，
不会伪报 `passed`）。

---

## 6. 本次交付的自动装配产物（验收 B 候选）

| 产物 | 说明 |
| --- | --- |
| `deliverables/calculator-auto/` | 自动装配的独立计算器工程：3 个兄弟模块（parser→ops、formatting）、3 份配对单测（21 条）、4 条集成测试、入口、README、两份契约、G1 清单、33 条 T-ACC 用例映射 |
| `deliverables/calculator-auto-evidence/` | 构建证据：阶段日志、测试输出、自检、功能验收（6 CLI + 400 题 + 有限值 + 工程自带测试）、G1 报告、T-ACC 用例执行/覆盖/基线报告、来源记录、两级返修演练 |
| `deliverables/wordcount-auto/` | 非计算器规格（文本统计工具）试跑产物，用于证明零计算器硬编码 |
| `deliverables/wordcount-auto-evidence/` | 同上证据 |

结果摘要（2026-12-13，主线 `6c159dd` / policy v2）：

- 自动装配：`stage1 → stage2 → stage3 → self_check → finalize` 全绿，`app_manifest.stage=verified`；
- 功能验收：`scripts/functional_check.py` 11/11 步通过（含 `batch-400`、`finite-400`、`project-tests`）；
- G1：`environment / cross_import / cli_smoke / cli_repeat / manifest_hashes` 全 passed
  （`docker` 按既有口径 `not_verified`）；
- T-ACC（policy v2，成员 6 完整门禁）：calculator 与 wordcount **均 `status=passed / exit=0`**，
  8 项检查全 passed（functional_check、g1_engineering、anti_shell、entry_behavior、
  integrity、case_execution 33/33、coverage 6/6 + 18/18、baseline）；
- 返修：单模块与集成级各有可复跑演练（`repair-drill/`、`tacc-repair-drill/`），
  集成级演练在返修后重跑完整 T-ACC 得到 `passed`；
- 换非计算器规格 `wordcount` 重跑，零改核心代码、零计算器关键词，并通过同一 T-ACC 门禁。

> 本次 T-ACC 基线由成员 3 以演练身份冻结；正式签收仍需成员 6 重新冻结基线、
> 成员 4 空目录重建复跑、成员 1 签收（见 `docs/ACCEPTANCE_TRACE.md`）。

---

## 7. 复现

```powershell
cd <repo>

# 1) 两条总装流水线（离线回放 provider）
py -3 modules/orchestrator/python/build_project.py `
  --spec cases/specs/calculator.spec.json `
  --profile cases/specs/calculator.app.json `
  --out deliverables --project-dir calculator-auto --evidence-dir calculator-auto-evidence `
  --provider transcript --transcript cases/specs/calculator.transcript.json

py -3 modules/orchestrator/python/build_project.py `
  --spec cases/specs/wordcount.spec.json `
  --profile cases/specs/wordcount.app.json `
  --out deliverables --project-dir wordcount-auto --evidence-dir wordcount-auto-evidence `
  --provider transcript --transcript cases/specs/wordcount.transcript.json

# 2) 外部验货（成员 6/1 口径）
py -3 scripts/functional_check.py --project deliverables/calculator-auto `
  --case cases/functional/calculator-auto.case.json `
  --run-id RUN-CALC-AUTO-001 --attempt-id FC-A1 `
  --out deliverables/calculator-auto-evidence/functional

py -3 modules/orchestrator/python/release_gate.py g1 --run-id RUN-CALC-AUTO-001 `
  --attempt-id G1-A1 --project deliverables/calculator-auto `
  --evidence-root deliverables/calculator-auto-evidence/g1 `
  --json deliverables/calculator-auto-evidence/g1/report.json

# 3) T-ACC（成员 6 的裁判）：先冻结基线，再用 cases+baseline 跑完整门禁
py -3 scripts/freeze_baseline.py `
  --workspace deliverables/calculator-auto `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --spec cases/specs/calculator.spec.json `
  --out deliverables/calculator-auto-evidence/tacc/BASELINE.json `
  --approved-by human:member6 --reason "policy v2 冻结"

py -3 scripts/run_t_acc.py --workspace deliverables/calculator-auto `
  --spec cases/specs/calculator.spec.json --policy docs/testing_policy.json `
  --cases deliverables/calculator-auto/tests/t_acc_cases.json `
  --baseline deliverables/calculator-auto-evidence/tacc/BASELINE.json `
  --out deliverables/calculator-auto-evidence/tacc/TACC-V2-A1/acceptance_report.json `
  --attempt-id TACC-V2-A1

# 4) 测试
py -3 -m unittest tests.test_scaffold_contract tests.test_testgen tests.test_assembly `
  tests.test_repair tests.test_codegen tests.test_build_project tests.test_workbench_entry `
  tests.test_tacc_repair
```

> 现有 `tacc/BASELINE.json` 的审批人是 `human:member3-rehearsal`，只用于离线演练；
> 正式验收必须由成员 6 用上面的命令重新冻结，旧报告不得复用。

---

## 8. 已知限制（交接给成员 1/4/6）

1. **T-ACC 已通过（演练基线）**：policy v2 完整门禁在本分支对 calculator / wordcount 均返回
   `passed / exit 0`（8 项检查全过）；但基线审批人是演练身份，正式签收仍需成员 6 重新冻结
   基线、成员 4 空目录重建复跑、成员 1 签收；
2. **本机无模型凭据**：验收 B 候选产物由离线回放 provider 生成（回复内容已入库、
   可审查），换成 `--provider live` + `.env` 即是真实模型路径，流水线代码不需要改；
3. **单模块单文件**：一个模块对应一个 `.py`，多文件模块需要在规格里拆开（`MULTI_PYTHON_PATH`）；
4. **图产品形态**：本轮只覆盖 CLI（`app_type=cli`）；`web/service` 需要成员 5 的
   `ui_structure` 与 HTTP 探活，契约已预留字段；
5. **CI 既有失败**：`tests.test_cli_bot_adapter` 在本机环境下报
   `Failed to find real location of ...python.exe`，已在干净 `origin/main` 上复现，
   与本次改动无关，需成员 1/6 在 CI 环境确认。
