# 成员 3：计算器应用工程交付说明

> 交付对象：成员 1（总验收）、成员 6（独立测试）
> 运行标识：`RUN-20261205-CALC`
> 工程尝试：`G1-A1` / 功能测试：`FC-A1` / ZIP：`G2-A2`
> 生成日期：2026-12-05

## 一、交付位置

| 内容 | 路径 | SHA-256 |
| --- | --- | --- |
| 工程目录 | `deliverables/calculator` | manifest：`f11a9655dd7d7bb8a5a6d542507ccead9afbffaeabd1941c0d995a9e73fc6bb9` |
| ZIP | `deliverables/release.zip` | `8b23f149d111191cfcdf753d42665915ef4699d0010cfda5770ab0ab644af1b7` |
| 门禁证据 | `deliverables/calculator-evidence` | — |
| 固定计划来源 | `deliverables/calculator-evidence/source` | — |

工程文件：

```text
calculator/
├── arith.py              # 命令行入口，同时提供 evaluate(expression)
├── ops.py                # 四则运算与结果格式化
├── README.md             # 启动与验收说明
├── requirements.txt      # 空：无第三方依赖
├── requirements.lock     # 空：无第三方依赖
└── manifest.json         # CLI 交付清单
```

## 二、启动方式

在工程目录或解压后的目录执行：

```bash
python arith.py "3 + 4"
```

预期输出：

```text
7
```

`README.md` 中包含同一条可执行命令。ZIP 解压后的目录结构与工程目录一致。

## 三、验收结果

### 1. G1：装配后的工程

```text
attempt: G1-A1
status: passed
```

关键检查：

- manifest 可读，工程文件与清单哈希/大小一致；
- Python 版本声明 `3.13` 与实际 `3.13.0` 一致；
- 独立 venv + requirements.lock + `pip check` 通过；
- 项目模块可导入；
- CLI 冒烟和重复执行通过。

报告：`deliverables/calculator-evidence/G1-A1\gate_report.json`

### 2. 功能测试：6 条 CLI + 400 题 + 有限值

```text
attempt: FC-A1
status: passed
```

| 场景 | 输入 | 实际 |
| --- | --- | --- |
| 整数 | `3 + 4` | `7`，退出码 0 |
| 负数与小数 | `-2.5 * 4` | `-10`，退出码 0 |
| 实数除法 | `7 / 2` | `3.5000`，退出码 0 |
| 实数除法 | `1 / 3` | `0.3333`，退出码 0 |
| 除零 | `1 / 0` | stderr `error: division by zero`，退出码 1 |
| 非法输入 | `2 +` | stderr `error: invalid expression`，退出码 1 |

批量结果：

```text
400/400 passed
```

有限值检查：

```json
{"planned": 400, "executed": 400, "failures": []}
```

报告与逐步证据：

`deliverables/calculator-evidence/FC-A1\`

### 3. G2：最终 ZIP

```text
attempt: G2-A2
status: passed
target_sha256: 8b23f149d111191cfcdf753d42665915ef4699d0010cfda5770ab0ab644af1b7
```

关键检查：

- ZIP 路径、重复条目、解压资源安全；
- 包内 `README.md`、`requirements.txt`、`requirements.lock`、`manifest.json` 齐全；
- 清单逐文件哈希和大小一致；
- 锁文件哈希一致；
- 最终 ZIP 解压后在干净 venv 中启动、CLI 冒烟和重复执行通过。

报告：`deliverables/calculator-evidence/G2-A2\gate_report.json`

## 四、来源与装配口径

本轮使用仓库现有固定样例和任务计划练通装配：

- 固定规格：`eval/cases/arith_spec.json`
- 固定计划：由 `modules/orchestrator/python/plan_adapter.py` 生成，任务为 `T1 / T1T / T1R`
- 计划源文件：`deliverables/calculator-evidence/source/plan.json`

`arith.py` 的运算语义按仓库参考实现 `eval/arith_ref.py` 的标准库规则装配；`ops.py`、统一入口、README、依赖文件、manifest 和 ZIP 由成员 3 补齐。主链路真实模型生成文件回填后，只需替换 `arith.py`/`ops.py` 并重新生成本说明中的 manifest/ZIP，验收入口不变。

## 五、已知边界

- 计划中的 `T1T` 命令是 300 题；本轮终验使用 `cases/functional/calculator.case.json` 的 400 题和有限值检查，符合交付说明。
- 工程没有额外 `tests/` 目录，`project_tests` 不在本轮 case 中；这是交付说明允许的口径。
- G1/G2 的 `docker` 检查为 `not_verified`，属于 P1 可选检查，不影响本轮 CLI 交付。
- 真实模型/实际主链路生成文件回填依赖成员 4、成员 1 的联调环境；当前交付为可独立运行、可复跑的装配工程。


