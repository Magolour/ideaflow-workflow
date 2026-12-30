# IdeaFlow 软件工程工作流

多智能体人机协同软件工程工作台：一句话想法 → 多角色需求澄清与规格冻结 → 任务计划与依赖编排 → 自动编码与单测 → T-ACC 独立验收 → 最终语义评审 → 交付确认与交付后返修。

## 核心架构与模块

| 路径 | 职责 | 状态 |
| --- | --- | --- |
| `start_ideaflow.py` / `start_ideaflow.bat` | 一键拉起三服务（需求 `8011` + 编排 `8012` + 工作台 `8080`） | 可用（自动加载 `.venv`、`.env` 与本地 CLI 配置） |
| `modules/requirements` | 多角色讨论、需求快照、A/B 草案评审、设计规格冻结与需求控制台 | 可用（离线 Mock / API / 本机角色 CLI 三模式） |
| `modules/orchestrator` | 计划适配与评审、DAG 编排、Agentic 编码与单测、G1/T-ACC 装配、最终语义评审与交付后返修 | 可用（已完整跑通入口 1/2 全链路与交付后返修闭环） |
| `modules/visualization` | 统一三栏工作台与聚合代理（阶段导航、依赖图、看板、检查器、历史回放） | 可用（唯一正式交付界面） |
| `contracts/v2` | 公共契约（JSON Schema + `openapi.yaml`）与正反样例 | 已生效，字段变更须先改契约、样例与测试 |
| `scripts/` | 统一 CI 门禁（`ci_guard.py`）、T-ACC 独立验收（`run_t_acc.py`）、功能校验与浏览器驱动 | 可用（Windows / Linux 双平台 CI 覆盖） |
| `eval/` | 多 Agent 与单 Agent 基线评测及冒烟脚本 | 可用 |
| `docs/` | 测试考纲、门禁规范、CLI 接入指南、契约与已知限制 | 已同步整理 |

主链路（唯一一条）：**想法 → 讨论与澄清 → 规格冻结 → 任务计划与依赖编排 → 编码与单测 → T-ACC 独立验收 → 最终语义评审 → 交付确认**。旧版编排器 `pm_breakdown`（一句话直接拆任务）已废弃。

---

## 快速开始（推荐：一键启动统一工作台）

需要 Python 3.11+；安装开发与测试依赖（含浏览器验收所需的 Playwright）：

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

复制并填写 `modules/orchestrator/python/.env`（参考 `modules/orchestrator/python/.env.example`，切勿提交密钥），或通过环境变量配置 `AI_BASE_URL` / `AI_API_KEY` / `AI_MODEL` 后运行：

```powershell
python start_ideaflow.py
```

### 3. 本机 CLI Bot 模式（Codex / CodeBuddy 等）

参考 `modules/requirements/cli-config.example.json` 在本地创建 `cli-config.local.json`（已被 `.gitignore` 忽略，不入库），配置详见 [本机角色 CLI 配置与联调](docs/REQUIREMENTS_CLI_QUICKSTART.md) 与 [CLI Bot 接入指南](docs/CLI_BOT_ADAPTER_GUIDE.md)：

```powershell
$env:IDEAFLOW_CLI_CONFIG = "<本地 cli-config.local.json 路径>"
$env:IDEAFLOW_AGENTIC_PROFILE = "cli-codebuddy-code"
$env:IDEAFLOW_AGENTIC_TIMEOUT = "900"
$env:IDEAFLOW_APPROVER_TOKEN = "<本机审批口令>"
python start_ideaflow.py --orch-backend cli
```

> 端口默认分布：需求服务 `8011`、编排器 `8012`、统一工作台 `8080`，均可通过 `--req-port` / `--orch-port` / `--port` 覆盖。

---

## 独立模块运行与命令行

- **需求工作台与命令行**（仅依赖 Python 标准库，详见 `modules/requirements/README.md`）：
  ```powershell
  cd modules\requirements
  python -m ideaflow.server --port 8011 --out runs
  # 或命令行直接运行讨论与提案
  python -m ideaflow.cli "做一个校园二手书交易小程序" -c "两周内出演示版" -o runs
  ```
- **编排器独立服务**（详见 `modules/orchestrator/README.md`）：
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
cd modules/requirements && python -m pytest tests -q
```

---

## 文档索引

- 仓库开发规范与红线：[AGENTS.md](AGENTS.md) · [CONTRIBUTING.md](CONTRIBUTING.md)
- 公共契约与接口约定：[contracts/README.md](contracts/README.md) · [docs/ASSEMBLY_CONTRACTS.md](docs/ASSEMBLY_CONTRACTS.md) · [docs/SPEC_COMMANDS.md](docs/SPEC_COMMANDS.md)
- 测试考纲与独立验收：[docs/testing_policy.md](docs/testing_policy.md) · [docs/QA_GATE.md](docs/QA_GATE.md) · [docs/TACC_ENVIRONMENT.md](docs/TACC_ENVIRONMENT.md) · [docs/FUNCTIONAL_CHECK.md](docs/FUNCTIONAL_CHECK.md)
- 本机 CLI 配置与接入：[docs/REQUIREMENTS_CLI_QUICKSTART.md](docs/REQUIREMENTS_CLI_QUICKSTART.md) · [docs/CLI_BOT_ADAPTER_GUIDE.md](docs/CLI_BOT_ADAPTER_GUIDE.md)
- 可观测与控制台：[docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) · [docs/CONSOLE.md](docs/CONSOLE.md)
- 当前已知限制与已解决记录：[docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md)
- 评测骨架：[eval/README.md](eval/README.md)
