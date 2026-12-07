# 成员 6 独立验收记录 · 2026-12-07

分工依据为整体返修 v1.3。被审查的主线基线为 `afda2559dd1d2a177254ba7cb013bd76847f1f3a`。本次检查器包含该提交之后的本地改动。

## 本次实测

测试依赖统一由根目录 `requirements-dev.txt` 提供，固定三项直接依赖的版本。它们的传递依赖由 pip 解析，本地实际安装清单可用 `python -m pip freeze` 保存。分组运行隔离宿主注入的 `GIT_CONFIG_*` 环境变量，避免 Windows 的环境变量恢复操作丢失空配置值后让 Git 夹具初始化失败。测试超时时保存已捕获的 stdout 和 stderr。

| 对象 | 实测结果 | 证据 |
| --- | --- | --- |
| 干净测试环境 | Windows，CPython 3.11.16。按根目录清单安装，`pip check` 通过 | 安装与全仓命令见 [QA_GATE](../docs/QA_GATE.md) |
| 历史离线运行 `verify-entry1-off` | 6 个核心编码任务全部 manual，12 条人工任务记录，已核实生成文件 0 个。检查器返回失败 | 本地 `artifacts/member6-final-review/offline.json` |
| 历史运行 `verify-entry1-live` | 完整哈希匹配 9 个生成文件。另有 17 条人工占位，交付中有 26 项未验证，最终校验拒绝放行。原始运行提交号未知 | 本地 `artifacts/member6-final-review/live.json` |
| 四组回归 | root 281、requirements 268、visualization 30、orchestrator 82，全组通过，失败、错误和跳过均为 0。分组之间存在重叠 | 本地 `artifacts/member6-final-02/artifacts/ci/report.json` 及同目录日志 |
| 最终针对性回归 | 29 条通过，包含损坏输入、报告覆盖保护、路径与哈希、人工门归属、NaN 和 Git 宿主环境隔离 | 本地 `artifacts/member6-final-targeted-v2.json` |
| 手工计算器对照 | 6 条 CLI 通过。批量检查输出 `400/400 passed`。有限值检查执行 400 次，失败 0 次。种子 20261130 | 本地 `artifacts/MEMBER6-BASELINE-02/`，含逐项请求、响应、退出码与报告 |
| 手工计算器括号与优先级 | 2 条补充 CLI 均失败，退出码 1，stderr 为 `error: invalid expression`。工程哈希与上一行相同 | 本地 `artifacts/MEMBER6-PRECEDENCE-01/` |

首次基准运行因沙箱中子虚拟环境的 ensurepip 失败而中断，其失败记录保留在 `artifacts/MEMBER6-BASELINE-01/`。第二次使用相同工程和用例，在新的独立环境复跑。手工基准工程哈希为 `0d5dff282c89214c3f2ea7915aff8f7fbb55dbad3e9896469aabe5db89108028`，用例哈希为 `700202e425e746fc37b6ccbc35e0562c822a71c063ea4cbfdaa96e7070304d4f`。该次运行标识为 `baseline-afda255`，规格和计划版本不适用于手工对照工程。

四组回归使用独立源码副本 `artifacts/member6-final-02/`。此后增加的报告输入检查、交付未验证拦截、单个核心人工占位拦截和超时输出保存，已通过最后一行的针对性回归。依赖实际安装清单位于 `artifacts/member6-dependencies.txt`。本机已验证 Windows，远程 Windows 与 Linux CI 待授权提交、推送后验证。修改保留在本地工作分支。

## 验收 A · 收到修复后的主线

从入口 1 在独立目录、端口和输出目录启动真模型运行，记录代码提交、需求侧运行编号、编排实例编号、规格版本、计划编号和计划版本。旧编排器可能复用实例编号，保留此次独立输出目录。

| 观察点 | 应保存的材料 |
| --- | --- |
| 需求与第 14 条 | 待答清单的阻断与可选数量、复合问句原文、阻断后恢复的同一任务 ID、刷新前后状态、重复提交的响应与事件数 |
| 计划与第 15 条 | 可控慢编排下四个阶段的页面时间线、批准事件、首次派发事件及其顺序 |
| 执行与交付 | 每个生成任务的写路径与证据、并发失败任务及其人工门归属、测试命令的参数和超时结果、页面占位与未验证数量、最终运行快照 |

运行结束后执行以下命令，将尖括号内容替换为该次实测值。

```text
python scripts/run_audit.py "<运行输出目录>" --revision <被测提交号> --json "artifacts/<验收编号>/source-audit.json"
```

校验器读取 `runtime_state.json`、任务引用的最新 `artifacts/ART-*/evidence.json` 及存在的 `summary.json`。按运行时 `kind=code` 识别核心编码任务，用 codegen 的落盘路径规则和证据 SHA-256 复核源码。待处理失败门按 `gate_type=task_failed` 与 `object_id` 匹配，队列明细暂按 `pending_gates[]` 读取。C-03 合入时用真实队列响应核对字段与计数口径。旧快照可从明细重算，缺少任务证据或发现矛盾会记录原因。报告的 passed 表示通过源码及运行状态检查。需求讨论、页面表现和功能正确性各自需要相应证据。

存在交付清单时，每项 acceptance 必须为 passed。报告同时记录快照 SHA-256、检查器 SHA-256、检查时间和装配工程哈希，便于对照复跑使用的具体文件。

任何核心 code 任务仅有 manual 证据都拒绝放行，避免其他任务生成的源码掩盖该任务的占位状态。

退出码 0 表示该检查通过，1 表示运行或证据不符合要求，2 表示命令参数或报告写入错误。已有报告文件会被保留，重跑使用新编号。

## 验收 B · 收到成员 3 的装配工程

1. 将同一轮输出目录和装配工程分别保存在独立位置。按 README 在干净空目录启动，保存实际命令、stdout、stderr 和退出码。
2. 核对运行目录里的源码与装配工程。下方命令逐文件检查相同相对路径和 SHA-256。若装配时改名，先取得成员 3 的路径映射，逐文件核对并附上结果。对装配新增的入口和其他文件逐项注明用途，检查业务逻辑是否另有来源。
3. 执行独立功能复跑。两条命令使用同一份装配工程，核对两份报告的 `project_sha256` 相同，并将功能报告的 `run_id` 与溯源报告核对。保留两个报告和每个步骤的原始请求、响应。

```text
python scripts/run_audit.py "<本轮输出目录>" --project "<装配工程目录>" --revision <被测提交号> --json "artifacts/<验收编号>/assembly-audit.json"
python scripts/functional_check.py --project "<装配工程目录>" --case cases/functional/calculator.case.json --run-id <本轮编排实例编号> --attempt-id <新的复跑编号>
```

六条 CLI 检查包括整数加法、负小数乘法、两种除法格式、除零和非法表达式。后两项同时核对 stderr 原文与非零退出码。数值检查要求 400/400、绝对误差 ≤ 1e-6，有限值检查要求同一种子 400/400。任一步失败都保留原始记录。这六条与 400 题批量检查都只覆盖二元式，括号与优先级另由下节补充用例覆盖，不并入本验收线。正式 A、B 的结论待修复后的真模型运行及同轮工程交付后填写。

## 补充 · 括号与优先级边界

`calculator.case.json` 的六条 CLI 都是二元式，400 题生成器也只造二元式，因此即使全绿也证明不了需求文本里的「支持带括号的表达式」。补充用例单独存放，不并入 `calculator.case.json`：那六条是分工文档确定的验收线，加进去等于改标准，会让验收 B 无条件失败。

```text
python scripts/functional_check.py --project "<装配工程目录>" --case cases/functional/calculator-precedence.case.json --run-id <本轮编排实例编号> --attempt-id <补充复跑编号>
```

对现存两份实现实测结果一致。手工对照工程 `deliverables/calculator/arith.py` 与参考实现 `eval/arith_ref.py` 都以 `error: invalid expression`、退出码 1 拒绝 `1 + 2 * 3` 和 `(1 + 2) * 3`，单独的数字 `3.5` 同样被拒，解析要求恰好三个空白分隔的记号。报告位于 `artifacts/MEMBER6-PRECEDENCE-01/`，其工程哈希与六条 CLI 全部通过的那次相同，两次结论对应同一份工程。

该用例失败时先定归因再报缺陷。规格的六条验收项里没有括号与优先级，属于需求侧验收口径缺失，与 NEW-02 同类，报成员 2；规格补齐后实现仍不过，才是生成或装配环节的问题，报成员 3 和成员 4。两者修法不同，合并上报会使责任无法落位。
