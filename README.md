<h1 align="center">
  IdeaFlow
</h1>

<p align="center">
  <img src="https://img.shields.io/badge/Windows%20%7C%20Linux%20%7C%20macOS-4493F8?style=flat-square" alt="Supported platforms: Windows, Linux, and macOS" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Architecture-Local--First-111111?style=flat-square" alt="Local-First" />
  <img src="https://img.shields.io/badge/Contracts-v2-2EA44F?style=flat-square" alt="Contracts v2" />
</p>

<h2 align="center">多智能体人机协同软件工程工作台</h2>

<p align="center">
  从一句话想法出发，经由受控多角色需求审稿与规格冻结、DAG 依赖编排、自动编码与单测、T-ACC 独立验收、最终语义评审到交付确认与局部返修，在一个本地优先的统一工作台中完成可控、可追溯的端到端软件交付。
</p>

<p align="center">
  <a href="#送审">送审</a> &middot;
  <a href="#核心特性">核心特性</a> &middot;
  <a href="#全链路架构与模块">全链路架构</a> &middot;
  <a href="#支持的运行模式与本机-cli">运行模式与 CLI</a> &middot;
  <a href="#快速开始">快速开始</a> &middot;
  <a href="#测试与-ci-门禁">测试与门禁</a> &middot;
  <a href="#文档索引">文档索引</a>
</p>

---

## 送审

本章节汇总《软件工程与项目实践》课程团队项目（第 7 组）的送审材料，所有送审文档与展示资料均位于本仓库 [`./送审/`](./送审/) 目录下。

### 1. 预答辩 PPT 与产品演示视频

- **预答辩 PPT（备注栏已内嵌逐页讲稿，第 12 页内嵌产品实机演示视频）**：[`./送审/IdeaFlow_预答辩汇报.pptx`](./送审/IdeaFlow_预答辩汇报.pptx)

### 2. 案例项目短介及库链接

1. **《高校教务管理系统 v2》（复杂全栈 Web 端到端闭环案例）**
   - **项目短介**：通过 IdeaFlow 入口 1（纯需求文本）以真实模型（Codex + CodeBuddy CLI）完整跑通「需求澄清 → 规格冻结 → DAG 计划 → 编码单测 → T-ACC 独立验收 → 最终语义评审 → 交付确认 → 交付后局部返修」全闭环。成品包含 **10 个模块、98 条冻结验收标准（ACC）、30+ 编排任务、621 项单元测试全通过、8/8 网页真机探活 0 报错**；最终语义评审检出 2 处真实源码边界漏洞并完成闭环修复（签收单 `DLV-0008`）；交付后针对 3 处前端交互细节仅定向返修 `T10`（耗时 183 秒）即自动刷新 G1 指纹并通过复验。
   - **案例项目仓库链接**：[`https://github.com/Magolour/ideaflow-jiaowu-system`](https://github.com/Magolour/ideaflow-jiaowu-system)（仓内需求与规格参考见 [`./docs/testing/jiaowu/`](./docs/testing/jiaowu/)）
2. **《贪吃蛇 Web v2.0（Snake v2.0）》（全栈交互与返修闭环案例）**
   - **项目短介**：用于验证 IdeaFlow 在交互式 Web 应用场景下的端到端规划、共享路径契约校验、类方法导出检查、前端非 Python ACC 页级探活及交付后重开返修能力。
   - **案例项目仓库链接**：[`https://github.com/Magolour/ideaflow-snake-web`](https://github.com/Magolour/ideaflow-snake-web)
3. **《Python 命令行计算器》（标准契约样本与基线评测案例）**
   - **项目短介**：平台标准规格与功能考题样本，用于跨模块契约对齐、离线回放演示与单/多 Agent 基线对比评测。
   - **仓内标准规格与考题**：[`./cases/specs/calculator.standard.spec.json`](./cases/specs/calculator.standard.spec.json) · [`./cases/functional/calculator.case.json`](./cases/functional/calculator.case.json)

### 3. 各辅助材料链接

- **送审目录导读与提交自查表**：[`./送审/README.md`](./送审/README.md)
- **项目迭代过程与工程笔记（457 次提交复盘）**：[`./送审/工程笔记/项目迭代与工程笔记.md`](./送审/工程笔记/项目迭代与工程笔记.md)
- **公共契约体系（`contracts/v2`，20+ JSON Schema & OpenAPI）**：[`./contracts/README.md`](./contracts/README.md)
- **测试考纲、独立验收（T-ACC）与质量门禁**：[`./docs/testing_policy.md`](./docs/testing_policy.md) · [`./docs/QA_GATE.md`](./docs/QA_GATE.md) · [`./docs/TACC_ENVIRONMENT.md`](./docs/TACC_ENVIRONMENT.md)
- **教务系统需求、规格与实测验收文档**：[`./docs/testing/jiaowu/`](./docs/testing/jiaowu/)
- **当前已知限制与历史问题收口记录**：[`./docs/KNOWN_ISSUES.md`](./docs/KNOWN_ISSUES.md)

---

## 核心特性

<table>
<tr>
<td width="50%" valign="top">

### 受控需求审稿会（6 审稿人 + 1 执笔人）

拒绝多角色无序群聊与“投票硬过”：6 位审稿人独立发散、独立挑刺并按原反例验货，1 位综合者唯一执笔维护结构化需求基线，程序自动合并同根因问题、执行 **23 项发布门禁** 与 SHA-256 哈希绑定。未过门禁绝不发布，绝不将“停止讨论”伪造成共识。

[需求模块说明 →](./modules/requirements/README.md)

</td>
<td width="50%" valign="top">

### 规格冻结与单一验收真相源

经过**待确认快照 → 人工核对确认 → 正式 PRD → A/B 工程设计评审 → 规格自审确认**，将口语化验收归一为带稳定 `ACC-*` 编号与来源哈希的结构化验收契约。下游计划、编码、单测与 T-ACC 只能映射和执行这些验收，不能私自改写或放宽口径。

[公共契约 v2 →](./contracts/README.md)

</td>
</tr>
<tr>
<td width="50%" valign="top">

### DAG 依赖编排与“生成不等于验证”

编排器读取冻结规格后自动生成模块依赖拓扑，每个模块拆分为**编码 + 单测 + 确定性评审**三件套。代码生成仅记为 `unverified`，必须经过真实命令执行、AST 签名/断言质量检查与防篡改校验才可标记通过，并拦截 CLI 零退出码额度耗尽与零改动假绿。

[编排器说明 →](./modules/orchestrator/README.md)

</td>
<td width="50%" valign="top">

### T-ACC 独立验收与最终语义评审

整机装配完成后进入独立裁判管道 **T-ACC**（G1 内容指纹防篡改 + 全量单测回归 + Playwright 真实起服务与浏览器探活），再叠加**分片最终语义评审**直接审查源码逻辑边界。两道防线互补，未通过的硬门禁不会被模型口头总结覆盖。

[验收考纲与门禁 →](./docs/testing_policy.md)

</td>
</tr>
<tr>
<td width="50%" valign="top">

### 统一三栏工作台与全过程回放

唯一正式交付界面聚合需求（`8011`）与编排（`8012`）双上游，提供阶段导航、流程/依赖图/看板三视图、五层验收面板、结构化检查器、质量门禁徽标与只读事件回放。关键节点（快照确认、规格确认、计划审批、交付确认）设置显式人工闸门。

[可视化工作台 →](./modules/visualization/README.md)

</td>
<td width="50%" valign="top">

### 交付后分钟级局部返修闭环

支持工程检查点保护与交付后定向返修：在工作台勾选单个模块任务并填写修改意见后，自动透传 `change_context` 重跑编码与单测、自动刷新 G1 内容指纹并重跑 T-ACC 验收，无需推倒重来即可完成局部体验与边界修复。

[工程迭代笔记 →](./送审/工程笔记/项目迭代与工程笔记.md)

</td>
</tr>
</table>

---

## 全链路架构与模块

唯一正式主链路（旧版编排器 `pm_breakdown` 一句话直接拆任务已废弃）：

```text
一句话想法 ─▶ 受控需求讨论（23 项门禁）─▶ 快照确认 / PRD / A-B 工程设计 ─▶ 规格冻结
         ─▶ 任务计划与 DAG 编排 ─▶ 编码 + 单测 + 确定性评审 ─▶ 整机装配与 T-ACC 独立验收
         ─▶ 分片最终语义评审 ─▶ 交付确认（支持检查点与交付后定向返修）
```

| 路径 | 职责 | 状态 |
| --- | --- | --- |
| [`start_ideaflow.py`](./start_ideaflow.py) / [`start_ideaflow.bat`](./start_ideaflow.bat) | 一键拉起三服务（需求 `8011` + 编排 `8012` + 工作台 `8080`） | 可用（自动加载 `.venv`、`.env` 与本地 CLI 配置） |
| [`modules/requirements`](./modules/requirements/README.md) | 6+1 多角色讨论、需求基线与 23 项门禁、快照/PRD、A/B 草案与规格冻结 | 可用（离线 Mock / API / 本机角色 CLI 三模式） |
| [`modules/orchestrator`](./modules/orchestrator/README.md) | 计划适配与评审、DAG 编排、Agentic 编码与单测、G1/T-ACC 装配、最终语义评审与交付后返修 | 可用（已完整跑通入口 1/2 全链路与交付后返修闭环） |
| [`modules/visualization`](./modules/visualization/README.md) | 统一三栏工作台与同源聚合代理（阶段导航、依赖图、看板、检查器、五层验收与回放） | 可用（唯一正式交付界面） |
| [`contracts/v2`](./contracts/README.md) | 20+ 份公共契约（JSON Schema + `openapi.yaml`）与正反样例 | 已生效，字段变更须先改契约、样例与测试 |
| [`scripts/`](./scripts/) | 统一 CI 门禁（`ci_guard.py`）、T-ACC 独立验收（`run_t_acc.py`）、功能校验与浏览器驱动 | 可用（Windows / Linux 双平台覆盖） |
| [`eval/`](./eval/README.md) | 多 Agent 与单 Agent 基线评测及冒烟脚本 | 可用 |
| [`docs/`](./docs/) | 测试考纲、门禁规范、CLI 接入指南、契约文档与已知限制 | 已同步整理 |

---

## 支持的运行模式与本机 CLI

IdeaFlow 采用双模调度器（`DualModeDispatcher`），同一套 JSON Schema 与业务校验器同时服务以下三种模式：

- **离线 Mock 模式**：无需 API Key 与网络，适合离线演示、回放与全仓回归测试。
- **OpenAI 兼容 API 模式**：通过 `.env` 或环境变量（`AI_BASE_URL` / `AI_API_KEY` / `AI_MODEL`）接入任意兼容接口。
- **本机角色 CLI Bot 模式**：直接调用本机已登录的原生编码 CLI，支持按角色分别绑定不同客户端与模型，默认提供 Windows AppContainer / Linux Landlock 沙箱隔离：
  - 内置配置支持：**Codex**、**WorkBuddy（CodeBuddy）**、**Claude Code**、**Gemini CLI**、**Qwen Code**、**OpenCode**
  - 支持通过 `json` 协议接入任意自定义本地模型包装器（详见 [本机角色 CLI 配置与联调](./docs/REQUIREMENTS_CLI_QUICKSTART.md) 与 [CLI Bot 接入指南](./docs/CLI_BOT_ADAPTER_GUIDE.md)）

---

## 快速开始

需要 **Python 3.11+** 与 **Git**；安装开发与浏览器验收依赖（Playwright）：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

### 1. 离线快速体验（Mock 模式，无需 API Key）

```powershell
python start_ideaflow.py --mock
```

自动启动三个本地服务并打开浏览器工作台：`http://127.0.0.1:8080/`（按 `Ctrl+C` 一键停止全部服务；加 `--no-browser` 不自动弹窗）。

### 2. API 模型模式

复制并填写 `modules/orchestrator/python/.env`（参考 `modules/orchestrator/python/.env.example`，切勿提交密钥），或配置 `AI_BASE_URL` / `AI_API_KEY` / `AI_MODEL` 后运行：

```powershell
python start_ideaflow.py
```

### 3. 本机 CLI Bot 模式（Codex / CodeBuddy 等）

参考 [`modules/requirements/cli-config.example.json`](./modules/requirements/cli-config.example.json) 在本地创建 `output/cli-config.local.json`（已被 `.gitignore` 忽略，不入库）：

```powershell
$env:IDEAFLOW_CLI_CONFIG = "<本地 cli-config.local.json 路径>"
$env:IDEAFLOW_AGENTIC_PROFILE = "cli-codebuddy-code"
$env:IDEAFLOW_AGENTIC_TIMEOUT = "900"
$env:IDEAFLOW_APPROVER_TOKEN = "<本机审批口令>"
python start_ideaflow.py --orch-backend cli
```

> 端口默认分布：需求服务 `8011`、编排器 `8012`、统一工作台 `8080`，均可通过 `--req-port` / `--orch-port` / `--port` 覆盖。

### 4. 独立模块运行

- **需求工作台与命令行**（仅依赖 Python 标准库，详见 [`modules/requirements/README.md`](./modules/requirements/README.md)）：
  ```powershell
  cd modules\requirements
  python -m ideaflow.server --port 8011 --out runs
  # 或命令行直接运行讨论与提案
  python -m ideaflow.cli "做一个校园二手书交易小程序" -c "两周内出演示版" -o runs
  ```
- **编排器独立服务**（详见 [`modules/orchestrator/README.md`](./modules/orchestrator/README.md)）：
  ```powershell
  python modules/orchestrator/python/agent.py serve --mock --host 127.0.0.1 --port 8012 --out output
  ```

---

## 测试与 CI 门禁

提交或合并前须运行全仓聚合门禁（覆盖 `root`、`requirements`、`visualization`、`orchestrator` 四组，零跳过、零失败）：

```powershell
# Windows 若开启本地代理，请先排除回环地址避免本地 HTTP 测试被代理拦截
$env:NO_PROXY = "127.0.0.1,localhost"; $env:HTTP_PROXY = ""; $env:HTTPS_PROXY = ""
python scripts/ci_guard.py --json artifacts/ci/report.json
```

日常迭代可先跑定向回归：

```powershell
# 编排 / 装配 / 工作台 / T-ACC 定向回归
python -m pytest tests/test_workbench_entry.py tests/test_workbench_tacc_wiring.py tests/test_observability.py tests/test_agentic_executor.py -q

# 需求模块全量单测（须在模块目录下运行）
cd modules/requirements; python -m pytest tests -q
```

---

## 文档索引

- **送审与工程复盘**：[送审目录导读](./送审/README.md) · [项目迭代与工程笔记](./送审/工程笔记/项目迭代与工程笔记.md)
- **仓库开发规范与协作**：[AGENTS.md](./AGENTS.md) · [CONTRIBUTING.md](./CONTRIBUTING.md)
- **公共契约与接口约定**：[contracts/README.md](./contracts/README.md) · [docs/ASSEMBLY_CONTRACTS.md](./docs/ASSEMBLY_CONTRACTS.md) · [docs/SPEC_COMMANDS.md](./docs/SPEC_COMMANDS.md)
- **测试考纲与独立验收**：[docs/testing_policy.md](./docs/testing_policy.md) · [docs/QA_GATE.md](./docs/QA_GATE.md) · [docs/TACC_ENVIRONMENT.md](./docs/TACC_ENVIRONMENT.md) · [docs/FUNCTIONAL_CHECK.md](./docs/FUNCTIONAL_CHECK.md)
- **本机 CLI 配置与接入**：[docs/REQUIREMENTS_CLI_QUICKSTART.md](./docs/REQUIREMENTS_CLI_QUICKSTART.md) · [docs/CLI_BOT_ADAPTER_GUIDE.md](./docs/CLI_BOT_ADAPTER_GUIDE.md)
- **可观测与控制台**：[docs/OBSERVABILITY.md](./docs/OBSERVABILITY.md) · [docs/CONSOLE.md](./docs/CONSOLE.md)
- **已知限制与解决记录**：[docs/KNOWN_ISSUES.md](./docs/KNOWN_ISSUES.md)
- **评测骨架**：[eval/README.md](./eval/README.md)
