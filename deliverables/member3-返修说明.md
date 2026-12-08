# 成员 3 返修说明（2026-12-07）

对应文档：`IdeaFlow_整体返修分工文档_v1.3.docx`
负责范围：代码生成与工程装配（NEW-06、OLD-05、C-01 的 codegen 侧）
核对基线：`origin/main afda255`

## 一、已完成

### 1. NEW-06：codegen 语法校验与缩进清洗

修改 `modules/orchestrator/python/codegen.py`：

- 模型代码在落盘前先做 `textwrap.dedent()`；
- 执行 `ast.parse()`，语法错误抛
  `CodegenError("SYNTAX_ERROR")`；
- 语法失败时**不创建目标文件**，不把坏代码交给后续任务。

新增 `tests/test_codegen.py` 回归：

- 首行整体缩进的代码会被清洗后正常落盘；
- 非法语法抛 `SYNTAX_ERROR`，目标文件不存在。

### 2. OLD-05：交付/证据目录固定 LF

修改根目录 `.gitattributes`：

```gitattributes
deliverables/** text eol=lf
deliverables/**/*.zip binary
```

并已把 `deliverables/` 下的文本证据统一为 LF，避免 Windows 检出时
`manifest.json` 的哈希漂移。当前 `git ls-files --eol` 显示交付文本为
`i/lf w/lf`，ZIP 仍按二进制处理。修复后在本机重新跑过：

```text
attempt: G1-LF-A1
status: passed
manifest_hashes: 全部项目文件与清单匹配
```

### 3. 验证结果

```text
python -m unittest tests.test_codegen
Ran 22 tests
OK

python -m unittest discover -s tests
Ran 270 tests
OK

modules/requirements: python -m unittest discover -s tests
Ran 268 tests
OK
```

没有修改 `contracts/**`、`modules/requirements/**` 或前端页面；没有加入
`.env`、`.llm_config.json` 或明文密钥。

## 二、C-01 codegen 侧现状

`codegen.target_path()` 已经保证：

- `write_paths` 有多个 `.py` 时拒绝（`MULTI_PATH`）；
- 只有一个 `.py` 时直接使用；
- 只给目录时按任务号落一个文件；
- 路径越界拒绝（`PATH_OUT_OF_SCOPE`）；
- 多文件回复拒绝（`MULTI_FILE`）。

跨任务“不得写同一路径”的最终约束属于 `plan_adapter.py` 的 C-01 契约，
需要成员 4 在计划生成侧锁定唯一 `write_paths`；codegen 不接收整张计划，
不能在单任务生成器内可靠判断其他任务。

## 三、未完成 / 依赖其他成员

### 真产物装配（验收 B）暂未完成

验收 B 要求工程源码来自**同一轮入口 1 真实生成输出目录**，并要求记录
提交号、`run_id`、`spec_version`、`plan_id` 和实际生成文件清单。

当前完成的是：

- codegen 语法与落盘安全修复；
- 上一轮 `deliverables/calculator/` 手工对照基准和 G1/G2/功能证据，仍保留但**不计为本轮真产物**。

阻塞项：

- 需要成员 4 / 成员 2 的主链路（入口 1）在修复后真实跑出一轮完整生成目录；
- 拿到这批真实源码后，成员 3 再做独立工程装配，补 README、依赖和溯源记录，交成员 6/1 复跑。

在该真产物输出可用前，不伪造“同一轮生成源码”的验收 B 证据。

### C-01 计划侧

需要成员 4 在 `plan_adapter.py` 保证每个 code 任务唯一 `.py`，同计划
跨任务零覆写；成员 3 侧 codegen 路径校验已就绪，待联调。
