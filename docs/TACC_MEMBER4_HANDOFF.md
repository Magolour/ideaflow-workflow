# 成员 4 对接 T-ACC（一页速查）

## 1. 只调一条命令

```bash
python scripts/run_t_acc.py \
  --workspace <工作区沙箱/工程目录> \
  --spec <spec.json> \
  --out <attempt目录>/acceptance_report.json \
  --baseline <工程目录外的基线.json>
```

- `--cases` 可省略，默认读 `workspace/tests/t_acc_cases.json`。
- `--baseline` **必须传**，且不能在工程目录里；缺失直接返回 2。
- 一个 attempt 一个输出目录，报告已存在会拒绝覆盖。

## 2. 第一次自修前冻结基线

```bash
python scripts/freeze_baseline.py \
  --workspace <工程目录> \
  --spec <spec.json> \
  --out <控制区>/baseline-v1.json \
  --approved-by human:成员4 \
  --reason "进入一级自修前冻结"
```

- 基线放在编排控制区，不要放进工程；
- 已存在的基线不会覆盖，新版本用新文件名；
- 默认 case 路径 `workspace/tests/t_acc_cases.json`，可用 `--cases` 指定。

## 3. 工程侧必须带的东西

| 文件 | 要求 |
|---|---|
| `requirements.lock` | 逐行 `name==version`；无依赖用空文件或只有注释；缺失返回 2 |
| `tests/t_acc_cases.json` | ACC 到测试的映射；每条核心 ACC 至少 normal/boundary/error |
| `scaffold_contract.json` | 含 `tests` 布局、每模块 `test_file`、`assembly` |
| `app_manifest.json` | 含 `functional_check`、`health_check`、`user_journeys` |
| 外部 CLI 用例 | 至少一条 external 用例，直接执行入口命令并断言输出；`--help` 不算 |

入口命令会按结构核验：`python -m <入口模块>` 或 `python <入口脚本>`，普通参数、`-c`、包装脚本都不算入口覆盖。

## 4. 退出码怎么处理

| 码 | 含义 | 处理 |
|---|---|---|
| 0 | 全部必需检查通过 | 交付 |
| 1 | 业务、覆盖、入口行为、完整性或防套壳失败 | 派成员 3 返修 |
| 2 | 输入缺失/映射无效/缺锁/缺基线 | 补齐输入，换新 attempt |
| 3 | 环境、G1 执行或裁判故障 | 恢复环境/裁判，保留已有证据 |

## 5. 报告看哪里

`acceptance_report.json`：

- `status` / `exit_code`：总判定；
- `checks[]`：`functional_check`、`g1_engineering`、`coverage`、`anti_shell`、`entry_behavior`、`integrity`、`baseline`、`case_execution`；
- `failures[]`：`code`、`category`、`target`、`expected`、`actual`、`retryable`；
- `coverage.missing_scenarios`：缺哪个 ACC 的哪类场景；
- `evidence[]`：逐 case 结果、functional、G1、AST、runtime、cleanup 的路径与哈希。

attempt 目录下还会生成 `environment/`、`functional/`、`g1/`、`acceptance_cases.json`、`environment/cleanup.json`。

## 6. 交互式 CLI（`stdin_session`）字段约定

规格侧（与成员 2 对齐）在 `spec.json` 顶层声明：

```json
"stdin_session": {
  "start_argv": ["python", "main.py"],
  "state_scope": "process",
  "eof": true,
  "cases": [{
    "acc": "ACC-01",
    "category": "normal",
    "steps": [
      {"input": "add S001 张三 软件2301", "stdout_contains": "added S001 张三 软件2301"},
      {"input": "get S001", "stdout_contains": "get S001 张三 软件2301"}
    ],
    "expected": {"exit_code": 0}
  }]
}
```

也可在单条 `acceptance[]` 上挂 `stdin_session`（同一字段集）。执行侧用例固定为
`execution.mode = "stdin_session"`、`command = start_argv`、`stdin_steps`、
`state_scope = "process"`、`eof = true`；`stdin_steps[].input` 支持字符串或字符串数组，
逐步断言支持 `stdout_contains` / `stderr_contains` / `stdout_equals` / `stderr_equals` /
`stdout_nonempty` / `stderr_nonempty`。`workbench_tacc` 在调用画像模型前检查能力与字段，
缺失立即阻断；`tacc/runner.py` 在同一进程内连续写入 stdin 并逐步校验输出。

## 7. 已知限制

- 入口行为首版只对 `app_type: cli` 强制；
- 包装脚本（`run.py` 再调 CLI）没有可验证证据，会被拒绝；
- pytest 参数化只做到 junit 近似 node ID，默认 unittest 不受影响；
- 非 CLI 形态、模块级导出覆盖仍在后续范围；
- 全仓 root CI 的 CLI adapter DLL 问题属于环境既有问题，需单独定位。
