# 功能测试执行器（functional_check）

> 定位：G1/G2 证明“能跑、包一致”，本工具证明“跑起来之后行为符合用例”。
> 判定完全确定，不调用 LLM；agent 只能辅助草拟用例或整理失败，不参与执行与判定。

## 1. 当前支持范围

| 步骤类型 | 用途 |
| --- | --- |
| `cli` | 在项目目录运行 `python <脚本> ...`，断言退出码、stdout、stderr |
| `command` | 运行外部校验命令（如 `eval/arith_check.py`），断言输出 |
| `finite` | 在独立子进程中对生成器产出的批量表达式逐条调用 `evaluate`，要求结果全部有限 |
| `project_tests` | 在干净 venv 中运行项目自带 unittest（或 pytest），零测试/失败/跳过都不通过 |
| `http` | 启动 case.server 后发 GET/POST/PUT/PATCH/DELETE，断言状态码、JSON 路径、body 包含 |

`--project` 支持目录或最终 ZIP；ZIP 先安全解压再测试，报告同时记录 ZIP 哈希与解压内容哈希。浏览器点击、数据库直连暂未实现；未知 `type` 直接按配置错误退出，不静默跳过。

## 2. 用法

```bash
python scripts/functional_check.py \
  --project <工程目录或 release.zip> \
  --case cases/functional/calculator.case.json \
  --run-id RUN-... \
  --attempt-id FC-...
```

可选：`--artifact release.zip` 记录并校验交付包哈希；`--out` 指定证据根目录；`--total-timeout` 控制整次执行上限。

退出码：

- `0` 全部通过；
- `1` 有用例失败或环境错误；
- `2` 入参、case、attempt 或配置错误。

## 3. case 格式

```json
{
  "schema_version": "1.1",
  "cases": [{
    "case_id": "calculator-core",
  "title": "计算器核心验收",
  "steps": [
    {"step_id": "int-add", "type": "cli", "argv": ["arith.py", "3 + 4"],
     "expect": {"exit_code": 0, "stdout": "7"}},
    {"step_id": "division-zero", "type": "cli", "argv": ["arith.py", "1 / 0"],
     "expect": {"exit_code": {"not": 0}, "stderr": "error: division by zero"}},
    {"step_id": "batch-400", "type": "command",
     "argv": ["{arith_check}", "--target", "{project}/arith.py",
              "--count", "400", "--seed", "20261130"],
     "timeout_seconds": 120,
     "expect": {"exit_code": 0, "stdout_contains": "400/400 passed"}},
    {"step_id": "finite-400", "type": "finite", "target": "arith.py",
     "count": 400, "seed": 20261130}
  ]
  }]
}
```

ZIP 输入会先做路径逃逸、重复条目、符号链接、条目数与解压体积预检。

`schema_version: 1.1` 使用 `cases[]` 支持一个文件多个用例；`1.0` 单 case 仍兼容。

步骤支持 `extract`（把响应 JSON 字段存为变量，后续用 `{{变量}}` 引用）和 `depends_on`（只能依赖前面的步骤；依赖未通过时本步记 not_verified）。

HTTP case 需要 `server` 配置：`argv`、`ready_path`、`timeout_seconds`；请求只发往本机临时端口。

占位符：`{python}`（venv 解释器）、`{project}`（临时项目目录）、`{arith_check}`（仓库校验脚本）。

断言：`exit_code`（整数或 `{"not": n}`）、`stdout` / `stderr`（去行尾空白后精确匹配）、`stdout_contains` / `stderr_contains`；HTTP 支持 `status`、`body_contains`、`json_path`（`equals` / `contains` / `length` / `tolerance` / `regex`）。

## 4. 执行流程

```
读 case → 校验 → 拒绝覆盖已有 attempt
  → 复制项目到临时目录
  → 建 venv、装 requirements.lock（如有）
  → 清环境变量、注入 UTF-8 与独立 PATH
  → 按 steps 执行
       cli/command：跑命令，断言退出码与输出；超时/输出超限记为 not_verified
       finite：子进程生成批量表达式，逐条 evaluate，检查 math.isfinite
       project_tests：干净 venv 跑项目自带 unittest，零测试/失败/跳过均不通过
  → 写 functional_report.json / functional_summary.md / repair_tickets.json
  → 临时目录整体清理
```

## 5. 证据

```text
artifacts/<attempt_id>/
├── functional_report.json     # 结论、项目哈希、case 哈希、每步状态
├── functional_summary.md
├── repair_tickets.json
└── cases/<case_id>/<step_id>/
    ├── request.json
    └── response.json
```

报告绑定：`project_sha256`、`artifact_sha256`（可选）、`case_sha256`、平台、时间。项目或 case 变化后，旧结论不能复用。

## 6. 判定规则

- 任一步 `failed` 或 `not_verified` → 整体不得为 `passed`；
- 超时、启动失败、输出超限属于执行未完成，记 `not_verified`，不能靠预期退出码蒙混通过；
- 启动/环境失败 → 整体 `failed`，写明原因；
- 未知步骤、空 steps、重复 step_id、非法 attempt → 退出 2；
- 同一 attempt 已有报告 → 拒绝覆盖，必须换新 attempt；
- 错误场景按预期断言：例如除零必须同时满足非零退出码和 `error: division by zero`，返回 500 不能冒充预期错误。

## 7. 与 G1/G2 的关系

| 工具 | 回答的问题 |
| --- | --- |
| G1 | 项目能否启动、探活、重启、导入 |
| functional_check | 启动后的行为是否符合用例 |
| G2 | 最终 ZIP 是否同一份、解包后能否启动 |

三者证据都落 `artifacts/<attempt_id>/`，报告互不替代。

## 8. 已知边界

- 只支持本机 CLI/命令、项目 unittest/pytest、函数级批量检查和 HTTP；浏览器未实现；
- `finite` 默认复用 `eval/arith_check.py` 的生成器，也可通过 `generator` / `generator_function` / `target_function` 指向其他生成器；
- 临时目录与 venv **不是安全沙箱**，不可信工程应在低权限隔离环境运行；
- 若组长的 case 格式与本文不同，应加独立适配层，不修改原始 case；
- 浏览器/数据库适配为后续版本；HTTP 已支持本机服务。
