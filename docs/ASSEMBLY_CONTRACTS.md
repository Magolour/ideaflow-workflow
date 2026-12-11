# 五步总装共享契约说明（`app-manifest` & `scaffold-contract`）

本说明用于统一成员 3（骨架/编码/自动装配）、成员 4（编排/双层核验与 `T-ACC` 验收）、成员 5（前端 Beta 入口与体检单）和成员 6（防套壳与终验）的接口口径，严禁任何针对计算器的硬编码特判。

## 1. 工程骨架契约：`contracts/v2/scaffold-contract.schema.json`

- **定位**：阶段 1 生成的“全屋施工总图纸”（`scaffold_contract.json`），打破旧 `codegen.py` 单任务孤岛，同时把测试布局写死在契约里。
- **核心字段**：
  - `directories` / `root_package`：统一目录结构（禁止 `..` 与绝对路径）。
  - `testing`：声明 `test_dir`、`framework`（纯 Python 工程默认推荐零依赖标准库 `unittest`，也支持 `pytest`）、`unit_command`、`integration_command`（禁止退化为 `py_compile`），以及防放水开关 `allow_test_mutation_in_heal: false`（一级自愈禁止通过删改测试断言凑绿）。
  - `modules[]`：声明每个兄弟模块的 `module_id`、`file_path`、`import_path`、配对单测 `test_file`（对齐 C-01 唯一写路径）、`exports`（公开签名）与 `allowed_imports`（允许 `import` 的兄弟模块）。
  - `shared_exceptions[]`：公共异常与推荐退出码（对齐 N-02，如参数错误退出码 2）。
  - `assembly`：声明入口文件 `entry_file`、跨模块集成测试 `integration_test_file` 及 AST 防套壳必查清单 `must_import_modules`。
  - `revision` / `revision_reason`：支持成员 4 一级自愈中 AI 提议修订骨架契约时递增留痕。
  - `ui_structure`：带 `web` / `gui` 界面产品时的轻量 UI 结构契约（纯 CLI 可省略）。

## 2. 成品运行清单：`contracts/v2/app-manifest.schema.json`

- **定位**：通用产线成品的机器可读“出厂使用说明书”（`app_manifest.json`）。
- **两阶段演进**：
  1. 阶段 1（骨架阶段）生成 `stage: "draft"` 初稿。
  2. 阶段 3（装配 + `T-ACC` 自动验收通过）对照真实落盘文件填实 `entrypoint`、`health_check`（G1 工程层探活：证明能启动）、`functional_check`（行为层功能测试：跑锚定 `ACC-xx` 的单元与集成测试，证明业务算得对）、`user_journeys`，写入 `verification`（含 `files_checked`、`anti_shell_passed`、`functional_passed`、`acceptance_report_path`）后升级为 `stage: "verified"`。
- **下游消费方**：
  - 成员 4：阶段 3 收口任务 `T-ACC` 依次执行 `functional_check` + G1 探活/AST 检查并输出轻量 `acceptance_report.json`；失败触发二级集成级自愈（≤ 2 轮）。
  - 成员 5：在交付区按 `entrypoint` 与 `acceptance_report_path` 渲染“Beta 用户入口 + 体检报告”。
  - 成员 6 & 未来阶段 3.5 总测 AI：按 `user_journeys` 与 `entrypoint` 执行黑盒试玩与空目录终验。

## 3. 正/反例夹具与自检命令

- 正例：`contracts/examples/app-manifest.normal.json`、`contracts/examples/scaffold-contract.normal.json`
- 反例：`contracts/examples/app-manifest.invalid.json`、`contracts/examples/scaffold-contract.invalid.json`
- 校验命令：`python -m unittest tests.test_contracts -v`
