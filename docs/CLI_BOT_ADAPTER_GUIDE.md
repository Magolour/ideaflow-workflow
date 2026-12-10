# CLI Bot 接入指南

成员 2（需求与规格）、3（代码生成）、4（编排）复用各自现有的 API 函数和业务校验器。成员 5（配置界面）按 `contracts/v2/role-runtime.schema.json` 保存模式和 CLI 参数。成员 6 可以用同一个接口做离线集成验证。既有 API 客户端的同步通道继续接收 API 配置，模块接入 dispatcher 后即可使用 CLI 绑定。

```python
from modules.cli_bot_adapter import DualModeDispatcher
from modules.llm_profiles import resolve

def call_api(*, role, runtime, prompt, context, schema):
    return existing_api_call(role, runtime, prompt, context)

bound = resolve(profile_data, module="requirements")
dispatcher = DualModeDispatcher(
    bound["roles"], default=bound["default"], api_call=call_api,
)
result = dispatcher.run(
    role_name, prompt=prompt, context=authorized_context,
    schema=output_schema, validator=validate_result,
)
```

独立调用可以把同一个角色配置传给 `run_cli_role(runtime, ...)`。内核允许任意角色名，API 和 CLI 都按同一份 JSON Schema 校验，并在宿主执行同一个 `validate_result(payload) -> dict`。现有角色绑定使用 `llm_profiles.resolve()`，新增模块也可以直接传角色配置映射。

CLI Profile 使用 `mode: "cli"` 和 `cli_config`，优先用数组设置 `command`。字符串采用 POSIX 引号规则。缺省超时 180 秒，进程失败可重试两次。将凭据留在宿主环境，仅通过 `env_allowlist` 放行 Bot 需要的变量。

Bot 在 `FLOW_WORKSPACE` 中运行，可用 `FLOW_PYTHON` 指向的 Python 执行 `-m modules.cli_bridge --help`。四个子命令都接收 `--workspace <dir>`。用 `context --json` 读取授权信息，`schema` 查看约束，`submit --stdin` 或 `submit --file <relative.json>` 提交，`status` 查看执行状态和重试次数。Bot 启动子命令时可用管道传入 JSON 或空输入。Schema 错误通过 stderr 返回 JSON Pointer，Bot 可在同一进程中修正重交。宿主业务校验失败后，下一次进程启动可在 `status.last_error` 看到原因。

默认通过 Windows AppContainer 或 Linux Landlock ABI 3+ 限制角色文件的读写和目录枚举。支持当前 Python 的单文件脚本及自包含可执行程序，系统运行时目录在 Linux 上可读。第三方 CLI 需要额外用户目录或运行时文件时，应先打包为独立程序，或在明确受信的部署中设置 `isolated_workspace: false`。运行依赖为 `jsonschema`，测试可安装 `requirements-dev.txt`。用 `on_attempt` 接收耗时和日志，调试时可用 `keep_workspace=True` 留存临时目录。[Windows AppContainer](https://learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer) · [Linux Landlock](https://kernel.org/doc/html/v6.11/userspace-api/landlock.html)
