# 本机角色 CLI 配置与联调

需求阶段可以调用本机已登录的模型客户端。每位组员在运行需求服务的电脑上安装客户端、完成登录并维护自己的配置。各阶段调用使用对应客户端自己的账号或 API 配额。没有 Codex 时，可选择其他已安装的客户端。

## 1. 建立本机配置

先在启动 IdeaFlow 的终端中确认已安装的客户端能执行。例如任选一个已安装客户端运行 `codex --version` 或 `codebuddy --version`。按该客户端的流程完成登录，先确认它能独立调用模型。版本检查只能确认命令可执行。

在仓库根目录复制[配置示例](../modules/requirements/cli-config.example.json)。本机配置放在已被 Git 忽略的 `output/` 下。

```powershell
New-Item -ItemType Directory -Force output | Out-Null
Copy-Item modules/requirements/cli-config.example.json output/cli-config.local.json
```

macOS 或 Linux 可执行以下命令。

```bash
mkdir -p output
cp modules/requirements/cli-config.example.json output/cli-config.local.json
```

编辑 `output/cli-config.local.json`。

- 将 `default_profile` 改为自己已安装的客户端编号。可选编号有 `codex`、`workbuddy`（命令为 `codebuddy`）、`claude`、`gemini`、`qwen`、`opencode`。只需安装一个客户端。
- `command` 是参数数组，第一项为可执行文件。同一终端找不到命令时，填写本机绝对路径，Windows 路径可使用正斜杠，例如 `"command": ["C:/Tools/codex.exe"]`。
- `model` 指定默认模型，`models` 列出额外可选模型。首次测试可省略 `model` 并保留空的 `models`，由客户端使用它自己的默认配置。
- 默认或已绑定到角色的客户端必须可执行。未安装且未绑定的备用项会从下拉选项中隐藏。客户端命令、协议和可选模型由服务端配置决定。
- 可在 `roles.tech` 中加入 `"profile": "workbuddy"`，让技术专家使用 WorkBuddy。其余角色仍沿用各自的配置或全局默认。没有 Codex 时，直接将 `default_profile` 改为 `workbuddy` 即可。
- 登录态和密钥由客户端管理。共享仓库只提交可移植示例，个人路径和真实配置留在本机。

自定义客户端可使用 `json` 协议。程序从 stdin 读取含 `stage`、`role`、`model` 和 `messages` 的 JSON 请求，向 stdout 返回对应阶段的 JSON 答复，诊断写 stderr。详情见[需求模块协议说明](../modules/requirements/README.md#web-工作台输入--生成--下载)。

## 2. 启动统一工作台

使用 Python 3.11。从仓库根目录运行。首次使用时安装编排器依赖。

```powershell
python -m pip install -r modules/orchestrator/python/requirements.txt
python start_ideaflow.py --mock --cli-config output/cli-config.local.json
```

浏览器打开 [http://127.0.0.1:8080/](http://127.0.0.1:8080/)。`--mock` 将下游编排器设为模拟模式，需求阶段由页面单独选择后端。`本机角色 CLI` 会实际调用客户端。`离线模板` 可用于完全离线演练。

如果找不到 CLI 选项，打开需求服务的 [健康检查](http://127.0.0.1:8011/api/health)。`cli_configured` 为 `true` 时检查 `cli_catalog` 的客户端和角色。为 `false` 时按 `cli_reason` 排查文件位置、JSON 格式、默认客户端和命令路径。修改启动参数或安装客户端后重启服务。

## 3. 运行一次计算器联调

1. 点击「新建运行 → 入口 1 · 需求文本」，输入 `做一个只用 Python 标准库的命令行计算器，支持加减乘除，除零要报错。`
2. 需求讨论方式选「本机角色 CLI」。单客户端可沿用默认设置。有多个客户端时，可先「应用到全部角色」，再给技术专家单独换一个客户端或模型。此处设置只用于本次运行。
3. 讨论规模可用「自动选择」。需要检查六个角色的发言和配置时，选「完整讨论」。首次只验证 CLI 调通时，可以把调用预算设为 3，达到预算后会等待确认。完成一轮规格生成通常需要更多调用。
4. 开始运行，核对进度和用量栏里的客户端、角色与阶段。按页面完成必要的需求确认。规格完成后选「导出规格 Markdown」，可同时导出 JSON 用于后续计划。需求产物默认写到 `modules/requirements/runs/`。
5. 记录测试使用的客户端、步骤和观察到的结果。若命令启动失败，核对同一终端中的 PATH。若 CLI 返回认证或额度错误，先在客户端确认登录、模型权限和额度。若内置校验失败，保留阶段、错误编号和相关日志，分享前去掉个人路径和敏感输入。

## 4. 不消耗模型额度的回归测试

从仓库根目录运行。测试使用本地替身，覆盖配置解析、角色选择、协议输出、进程停止和 Web 入口。

```powershell
cd modules/requirements
python -m unittest discover -s tests -p "test_cli*.py"
python -m unittest discover -s tests
```
