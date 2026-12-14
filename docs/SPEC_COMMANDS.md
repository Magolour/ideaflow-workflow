# 规格命令、写路径与 PRD 约定

## 1. 验收项里的命令

需求原文包含命令时，模块的 `acceptance_items` **追加一条单独的验收项**：

```json
"acceptance_items": ["在 5 台设备上完成主流程", "cmd: pytest tests/test_add.py"]
```

规则：

- 必须单独成项，不能拼进 `criterion` 文本：计划生成（`plan_adapter`）与执行器只认
  “以 `cmd:` 开头”的验收项，拼在句子里会被忽略，退回 `py_compile` 或人工证据；
- 支持 `python` / `python3` / `pytest` / `node` / `npm` / `pnpm` / `yarn` / `bash` / `sh` / `go test`；
- 只取原文里真实出现的命令，不生成猜测命令；
- 只有文件路径没有命令时，`.py` 默认补 `python <path>`；
- 命令里还有 `<...>` / `{...}` 占位符，或以参数（`-`）结尾时**不写命令**，
  等占位符替换实现后再放行，避免入口 1 跑一条必然失败的命令。

对应模块的 `write_paths` 写入命令涉及的代码文件：

```json
"write_paths": ["eval/arith_check.py"]
```

## 2. 占位符约定（待成员 4 确认）

为让命令引用动态生成的文件，约定：

| 占位符 | 替换为 |
| --- | --- |
| `{file}` | `write_paths` 的第一个路径 |
| `{files}` | `write_paths` 以空格连接 |
| `{workspace}` | 运行工作区根目录 |

示例：

```text
cmd: python {file} --input cases/arith.json
```

执行侧在启动子进程前做字符串替换，不交给 shell 展开。

路径约束：

- `write_paths` 只允许仓库/工作区相对路径；
- 禁止绝对路径、`..` 越界；
- 不存在的路径不自动创建。

## 3. PRD 与规格同目录

`specflow.run(discuss=True, confirm="真实确认人")` 在讨论结束后：

```text
<run>/proposal.md        讨论提案，不等于 PRD
<run>/prd.md             从已确认快照生成的 PRD
<run>/prd.vN.md          版本化 PRD
<run>/spec.vN.md
<run>/spec.vN.json
```

`prd.md` 只读取已确认快照，不使用 `proposal.md` 或规格正文。缺少真实确认人时
不生成 PRD，也不写默认签核。

在统一工作台入口 1 填写需求确认人。调用 `POST /api/generate` 时，`flow: "spec"` 必须
提供非空的 `confirmed_by`，仅生成讨论提案的 `flow: "proposal"` 可省略。
需求签核用于生成 PRD，设计规格在交给编排器前仍需核对确认。

| 下载参数 | 对应文件 |
| --- | --- |
| `artifact=proposal` | 讨论提案 `proposal.md` |
| `artifact=prd` | 已签核的 `prd.md`，旧运行可读取对应快照版本的 `prd.vN.md` |
| `artifact=snapshot` | `snapshot.json` |

`GET /api/run?id=<run_id>` 的 `files` 与 `flow.json` 的 `artifacts` 分别列出本次
生成的 PRD 和讨论提案。按需求编号查询追溯记录可调用
`GET /api/spec/trace?run_id=<run_id>&requirement_id=R-01`。

## 4. 当前实现位置

- 命令提取：`ideaflow/spec.py` 的 `command_for`
- 验收命令：`acceptance_for`
- 模块写路径：`build_spec`
- PRD 输出：`ideaflow/specflow.py`
