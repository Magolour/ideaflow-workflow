# 当前限制与待办

> 说明：本文件最初记录首次导入时的状态。2026-11-26 复核后，已解决项移到文末，
> 未解决项保留在上表。作业 3 的能力清单与排期见 `docs/W11_OBSERVABILITY.md`。

## 仍未解决

| 限制 | 现状 | 归属 |
| --- | --- | --- |
| 8012 CLI 网络与认证 | 旧事件没有流状态，不能据超时判断模型生成过慢。新失败摘要记录耗时、stdin、输出字节数、最近事件及重连次数，不记录原文。持续重连跨 30 秒后再次收到重连事件或 AGY 资格检查 EOF，按配置退避重试；明确的套接字拒绝、认证失败及额度不足不重试。请在允许联网且已登录的启动环境复验九模块画像，失败时保留人工门。 | 成员 4 |
| 无命令的任务仍要等 AI 回报完成 | 执行器已接入：`cmd:` 走真实命令，`codegen:<model>` 走 T-19 生成，其余记 `manual`；测试任务已能带命令，但只有单文件 Python 有默认命令（`py_compile`），其他技术栈仍 `unverified` | 成员 3/4 |
| 工程恢复范围（M1–M3） | 8012 从工程会话或检查点重建实例，保留人工门。运行中异常中断标记为 `interrupted`。切换会协调已绑定的 8011 任务暂停，回退只恢复需求运行引用，不回放 8011 内存线程或撤销历史讨论。回退默认暂停，冻结前回退重新分配 T-ACC 作用域。旧工作区不会自动导入。 | 成员 4 |
| 网页跳过提示与后端将 skipped 视为依赖满足的行为不一致 | 仍未对齐口径 | 成员 4/5 |
| 未验证真实模型的拆解质量和跨产品通用性 | 真实模型只跑过校园二手书一个想法；估时与验收文案的质量问题见 `docs/SPEC_QUALITY.md` | 全员 |

## 已解决（2026-11-26 复核）

| 原限制 | 现状 | 证据 |
| --- | --- | --- |
| 上下游模块尚未集成，需求和可视化模块为协作占位 | 已打通：想法 → 讨论 → 规格 → 计划 → 编排 → 交付，真实模型全程跑通 | `output/front-live/`；`docs/MEMBER_1_ACCEPTANCE.md` |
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
