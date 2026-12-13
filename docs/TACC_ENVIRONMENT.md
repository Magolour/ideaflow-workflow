# T-ACC 执行环境归属（v0.4）

> 状态：**已实现**：`runtime.py`、上下文入口、G1 适配与 AST 已接入 `run_t_acc`；锁文件规则仍待成员 3 确认。
> 依据：`成员6_统一测试裁判与独立抽查_v2.6.docx`——T-ACC 四权分立：产物归成员 3，工作区沙箱与执行管道归成员 4，`run_t_acc`（含 G1 / venv / 质量底线 / AST / 防放水）归成员 6，最终签收归成员 1。
> 适用范围：`scripts/run_t_acc.py` 及其调用的 case 执行器、`functional_check`、G1。
> 相关判据：`docs/testing_policy.md`。

## 1. 要解决的问题

现在三处各自准备环境：

- `functional_check.prepare_project()` 复制工程并创建 venv；锁文件缺失时静默按“无依赖”处理。
- G1 的 `_runtime()` 另建临时 venv，要求 `requirements.lock` 存在且哈希与清单一致。
- case 执行器默认使用宿主 `sys.executable`。

结果是同一份工程可能被复制多次、建多个 venv、用不同解释器，证据目录和清理责任也不清楚。
本约定只解决一件事：

**每个 attempt 只准备一次环境，后续所有检查复用同一个解释器和工程快照。**

## 2. 职责归属

| 事项 | 归属 | 说明 |
|---|---|---|
| 工作区沙箱 | 成员 4 | 提供原始工程目录和隔离边界 |
| 调用 T-ACC、消费报告、派发返修 | 成员 4 | 只调用唯一入口 `run_t_acc`，不单独调用各检查器 |
| 工程快照 | `run_t_acc` | 固定本次执行的工程内容，后续检查只读这一份 |
| venv 创建、依赖安装 | `run_t_acc` 的公共环境模块 | 每个 attempt 一次 |
| case 执行、`functional_check`、G1 | `run_t_acc` 内部调用 | 接收现成环境，不再自己建 venv、不再复制工程 |
| 证据目录 | `run_t_acc` | 本次 attempt 分区保存，报告引用路径与哈希 |
| 清理 | `run_t_acc` | 只清理本次创建并登记的资源 |

**与 v2.6 的对应。** v2.6 明确：成员 4 只建工作区沙箱并调起 `run_t_acc.py`，不另建 venv；
venv 与依赖安装由本工具负责。上表按此执行，v2.6 里“由 G1 / 本工具负责”统一落到“本工具建一次、G1 复用”。

**判定出口只有一个。** 成员 4 发起 T-ACC 后，由 `run_t_acc` 持有环境、依次调用各检查器并输出总报告；
检查器不单独产出验收结论，否则会重新出现多个环境和多个判定出口。

**环境生命周期归 T-ACC。** 下游检查器只使用上下文里的环境，不创建、不清理；
`functional_check` / G1 保留独立 CLI 入口自行运行时，由各自的公共环境逻辑承担同样的创建与清理责任。

**快照只读是指受保护内容只读。** 源码、测试、契约、锁文件在执行前后必须一致；
服务、数据库和测试产生的运行输出允许写入单独指定的运行数据目录，不写回快照受保护路径。

## 3. 锁文件规则

- 首版固定使用工程内 `requirements.lock`。
- 每条依赖必须是 `name==version`（可带 extras），安装时使用 `--no-deps`，安装后执行 `pip check`；
  G1 现有的逐行正则可以直接复用。
- 空文件或只有注释表示“无第三方依赖”，这是合法状态。
- **缺少锁文件判输入错误 2**，不默认“无依赖”；缺锁可能是生成遗漏。
  这会改变 `functional_check` 当前“无锁即无依赖”的行为。
- 锁文件必须同时包含运行依赖和测试依赖：使用 pytest 的工程，锁中要有 pytest 及完整传递依赖；
  空锁只适用于只用标准库 `unittest` 的工程。
- 拒绝未锁定版本、路径、URL、安装选项和浮动范围。
- `requirements.txt` 只作说明，实际安装始终依据 `requirements.lock`。
- 下游执行器不得临时补装依赖；缺依赖就是环境失败。

## 4. 执行顺序

```text
输入与基线检查
→ 固定工程快照
→ 创建一次 venv，安装锁定依赖
→ case 执行
→ functional_check
→ G1 导入、启动、探活
→ 复核工程与基线
→ 汇总报告
→ 清理本次资源
```

**环境准备完成前，不执行被测业务代码。**
基线缺失或不一致时，不进入环境准备和 case 执行。

## 5. 运行上下文（内部协议）

`run_t_acc` 生成一份只读上下文，传给下游：

| 字段 | 含义 |
|---|---|
| `attempt_id` | 本次尝试编号 |
| `project_root` | 固定的工程快照绝对路径 |
| `venv_root` | 本次 venv 绝对路径 |
| `python_executable` | venv 内 Python 绝对路径 |
| `python_version` | 子进程查询到的实际版本 |
| `environment` | 清理后的环境变量，仅内存传递 |
| `lock_sha256` | 实际安装的锁文件哈希 |
| `project_sha256` | 执行前工程哈希 |
| `import_roots` | 从工程布局解析并验证的导入目录 |
| `evidence_dir` | 本次 attempt 证据目录 |
| `deadline` | 从 T-ACC 启动时计算的绝对截止时间，安装依赖、case、functional_check 与 G1 共用剩余时间 |

下游收到上下文后：

- 验证解释器存在且属于该 venv；
- 默认工作目录使用 `project_root`；
- 使用统一清洁环境变量（清 `PYTHON*` / `PIP_*` / `CONDA*` / 凭证类变量，设 `PYTHONNOUSERSITE`）；
- 启动命令首项的 `python` / `python3` / `{python}` 替换为该解释器，
  普通业务参数不替换；
- 只使用环境，不重建、不补装、不清理；
- 报告只记录环境摘要，不写完整环境变量。

## 6. 失败码

| 原因码 | 退出码 | 含义 |
|---|---:|---|
| `LOCK_MISSING` / `LOCK_INVALID` | 2 | 缺少或不可接受的依赖定义 |
| `RUNTIME_INCOMPATIBLE` | 3 | 当前机器无法满足声明的 Python 版本 |
| `VENV_CREATE_FAILED` | 3 | 创建 venv 失败 |
| `DEPENDENCY_INSTALL_FAILED` | 3 | 依赖安装失败 |
| `DEPENDENCY_CHECK_FAILED` | 3 | `pip check` 失败 |

环境失败后，case、`functional_check`、G1 以及任何依赖该环境的检查都标记为未执行，
并引用同一条环境原因；不能把一次环境故障拆成多条业务失败。

对外对接口径：成员 4 只按 `0 / 非 0` 判定；`1 / 2 / 3` 用于报告分类和定位，不改变“非 0 即不放行”。

## 7. 证据目录

```text
attempt/
  acceptance_report.json
  acceptance_cases.json
  environment/
    runtime.json
    install.log
    pip-check.log
  cases/
  functional/
  g1/
  cleanup.json
```

venv 和临时工程放在独立临时目录，**报告引用的证据在清理后仍保留**。

## 8. 清理与安全

- `run_t_acc` 记录本次创建的资源，只清理这些资源。
- 先保存执行结果，再清理，最后把清理状态写入报告（`cleanup.json` 与报告引用）。
- 清理失败保留原始失败原因，并明确资源是否残留，不能用清理问题覆盖原始故障。
- 停止本次启动的子进程和服务，不终止成员 4 的沙箱进程。
- 清理宿主环境变量中的 Python、Conda、pip 配置和凭证变量。
- venv 使用绝对解释器运行，禁止用户站点包混入。

## 9. 验证顺序与场景

分三段验证：**先单独验证公共环境模块，再接入三个消费者，最后验证复用效果与独立入口兼容性。**

1. **环境模块单独验证**：空锁、有锁定依赖、缺锁、非法锁、安装失败、Python 版本不满足、超时中断。
2. **接入三个消费者**：case、`functional_check`、G1 使用上下文里的同一解释器；好工程通过，坏工程失败。
3. **复用与兼容**：整个 attempt 只创建一个 venv，证据落盘，清理状态可查；两个检查器独立 CLI 回归通过。

| 场景 | 期望结果 |
|---|---|
| 空锁文件（只有注释）的标准库工程 | 环境准备通过，case 正常执行 |
| 有锁定依赖的工程 | 只创建一个 venv，case / `functional_check` / G1 使用同一解释器 |
| 宿主已装该依赖、锁中遗漏 | 干净环境暴露导入失败，记为环境失败而非业务失败 |
| 缺锁 / 非法锁 / 安装失败 / Python 版本不满足 | 报告写明确原因，所有依赖该环境的检查标记未执行，退出码 2 或 3 |
| 工程路径含中文和空格 | 各执行器使用同一绝对解释器，结果一致 |
| 超时或中断 | 子进程停止，证据保留，清理状态写入报告 |
| `functional_check` / G1 各自独立 CLI 调用 | 原有调用方式回归通过 |

**本地验证（2026-12-12，标准库样例）**：完整工程退出 0，functional_check / G1 / coverage /
anti_shell / entry_behavior / integrity / baseline 全部 passed，cleanup 为 ok；业务算错退出 1；
入口固定输出 999、只把上游调用放在未调用函数里，退出 1（`MODULE_NOT_CALLED`）；
缺锁退出 2（`LOCK_MISSING`，case 未执行）；缺基线退出 2；基线漂移退出 1（`BASELINE_DRIFT`，case 未执行）；
functional 阶段修改 `tests/` 文件，退出 1（`BASELINE_DRIFT` + `INTEGRITY_VIOLATION`，列出被改文件）。
有锁定依赖与安装失败分支由单测覆盖，尚未接入成员 3 的真实工程。

**回归范围（2026-12-13）**：T-ACC 相关 57 项测试通过；`ci_guard` 的 requirements（349）、
visualization（42）、orchestrator（86）全绿。root 组在主线基线上存在既有的 CLI adapter
沙箱问题（Windows 下 `0xC0000135` / 清理竞态），按本周范围约定本分支不包含 CLI Bot 修复，
因此 root 记为已知基线红，不计入本 PR 的通过结论。

## 10. 待确认与待约定

1. **成员 3**：接受“空 `requirements.lock` 表示无依赖、缺锁判 2”，以及锁文件需包含测试依赖？
2. **成员 4**：管道调用需要加 `--baseline`，基线文件放在沙箱外；冻结用 `scripts/freeze_baseline.py`。
   缺少可信基线时 `run_t_acc` 直接返回 2，不会退化成“无基线也放行”。对接细节见 `docs/TACC_MEMBER4_HANDOFF.md`。
3. **成员 1**：v2.6 的“ACC → functional case 生成”是指读取并校验 `tests/t_acc_cases.json` 映射，
   还是要求 `run_t_acc` 自动生成 case？两种实现工作量差别很大，需要定口径。

成员 4 的沙箱/venv 归属已由 v2.6 确认，不再列为待确认；
`functional_check` 与 G1 改为接收现成环境属于工具内部调整，知会成员 1 / 4 即可。

## 11. 已实现与后续

- 已实现：`scripts/freeze_baseline.py`（工程外冻结、拒绝覆盖）、
  `scripts/tacc/runtime.py`（快照、一次 venv、锁安装、统一预算、清理）、
  `functional_check` 命令执行、G1 上下文入口与 `app_manifest` 适配、AST 防套壳、真实退出码 0/1/2/3。
- `functional_check.py` 的 `prepare_project()` 仍保留给独立 CLI，T-ACC 不再调用它。
- 入口行为要求（首版对 CLI 强制）：至少一条 **external** 用例真实执行入口命令并断言输出；
  入参按结构核验——`python -m <入口模块>` 的模块名必须精确一致，脚本启动必须解析后与声明入口路径一致；
  `integration` 标签、`--help`、`-c` 命令、普通参数或无法证明的包装脚本都不算。
  AST 只统计入口可达调用链，支持普通函数、辅助函数和类实例方法。
- 全部检查结束后复核受保护文件（src、tests、契约、锁文件），运行期间被修改即判失败。
- CLI Bot 的 Windows 沙箱运行库/PATH 改动已拆到 `feat/member6-cli-bot-sandbox`，本周不并入。
- 后续：pytest 参数化选择器的完整机器 ID、成员 3 真实工程联调、400 题独立抽查与验收 B。
