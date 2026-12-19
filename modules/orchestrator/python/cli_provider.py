"""Role routing for the orchestrator. Transport and JSONL parsing belong to requirements."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time


class CLIError(RuntimeError):
    def __init__(self, code, role, detail, raw_output=""):
        self.code = code
        self.role = role
        self.raw_output = str(raw_output or "")
        super().__init__(f"{code} [{role}] {detail}")


def backend_name(backend=None):
    mode = backend or os.getenv("IDEAFLOW_ORCH_BACKEND") or "api"
    if mode not in ("api", "cli"):
        raise ValueError("backend 必须为 api 或 cli")
    return mode


def request_role(request_id):
    stage = (request_id or "codegen").split(":", 1)[0]
    return {"profile": "product_profile", "deps": "spec_parse"}.get(stage, stage)


class OrchestratorCLIProvider:
    name = "cli"

    def __init__(self, config_path=None):
        # Standalone scripts run with only the orchestrator's python/ on sys.path.
        modules = str(Path(__file__).resolve().parents[2])
        if modules not in sys.path:
            sys.path.insert(0, modules)
        from requirements.ideaflow import cli_agent
        self.transport = cli_agent
        try:
            self.profiles, _ = cli_agent.cli_settings(config_path=config_path, orchestrator=True)
        except cli_agent.ContractError as exc:
            raise CLIError(exc.code, "config", str(exc)) from None

    def __call__(self, system: str, user: str, *, role: str = "codegen",
                 request_id: str | None = None) -> str:
        return self._request(system, user, role, request_id, parse_json=False)

    def _request(self, system, user, role, request_id, *, parse_json):
        transport = getattr(self, "transport", None)
        if role not in self.profiles or (transport is not None and role not in transport.ORCHESTRATOR_ROLES):
            raise CLIError("CLI_UNKNOWN_ROLE", role, "未知编排角色")
        profile = self.profiles[role]
        header = (f"role={role} request_id={request_id or role}\n"
                  "这是纯文本结构化输出任务：禁止调用工具、读写文件或执行命令，"
                  "只返回要求的 JSON 对象。\n")
        messages = [{"role": "system", "content": header + system},
                    {"role": "user", "content": user}]
        for attempt in range(profile.retries + 1):
            if transport is None:
                if not parse_json:
                    raise CLIError("CLI_START_FAILED", role, "未初始化 CLI 传输")
                text = self(system, messages[-1]["content"], role=role, request_id=request_id)
            else:
                text = self._call_transport(profile, messages, role, attempt)
                if text is None:
                    continue
            if not parse_json:
                return text
            try:
                return self._extract_json_object(text)
            except (ValueError, RecursionError):
                if attempt >= profile.retries:
                    raise CLIError("CLI_BAD_JSON", role, "模型答复必须是 JSON 对象",
                                   raw_output=text[:4000]) from None
                messages[-1]["content"] = (
                    user + f"\n\n上次回答无法解析为合法 JSON 对象（收到 {len(text)} 个字符）。"
                    "请只返回一个 JSON 对象，不要 Markdown、代码围栏或解释，并严格满足上述字段要求。")

    def _call_transport(self, profile, messages, role, attempt):
        control = self.transport.CliControl(track_attempt=True)
        try:
            text, _ = self.transport.call_cli(profile, messages, stage=role,
                                              role=role, temperature=0.2, control=control)
            return text
        except self.transport.ContractError as exc:
            if attempt < profile.retries and exc.code in {
                    "CLI_BAD_OUTPUT", "CLI_TURN_FAILED", "CLI_EXIT_FAILED", "CLI_NETWORK_UNAVAILABLE"}:
                if exc.code == "CLI_NETWORK_UNAVAILABLE":
                    time.sleep(2 ** attempt)
                return None
            # Never put untrusted CLI stdout/stderr or prompt text into the event log.
            detail = {"CLI_TIMEOUT": f"调用超时（{profile.timeout:g} 秒）",
                      "CLI_BAD_OUTPUT": f"输出不符合 {profile.protocol}",
                      "CLI_AUTH_REQUIRED": "认证失败或超时，请检查网络及 CLI 登录状态",
                      "CLI_NETWORK_DENIED": "套接字访问被拒绝（10013），请检查网络权限",
                      "CLI_NETWORK_UNAVAILABLE": "网络重连持续失败或资格检查连接中断",
                      "CLI_QUOTA_EXHAUSTED": "请检查 CLI 账户额度",
                      "CLI_START_FAILED": "无法启动本地 CLI",
                      "CLI_EXIT_FAILED": "CLI 非零退出"}.get(exc.code, "CLI 调用失败")
            summary = control.diagnostics.summary
            raise CLIError(exc.code, role, f"{detail} attempt={attempt + 1} {summary}") from None

    @staticmethod
    def _extract_json_object(text: str) -> dict:
        candidates = [text.strip()]
        for match in re.finditer(r"```(?:json)?\s*\r?\n(.*?)```", text, re.S | re.I):
            candidates.append(match.group(1).strip())
        decoder = json.JSONDecoder()
        for candidate in candidates:
            if not candidate:
                continue
            try:
                result = json.loads(candidate)
                if isinstance(result, dict):
                    return result
            except (ValueError, RecursionError):
                pass
            idx = candidate.find("{")
            while idx != -1:
                try:
                    result, _ = decoder.raw_decode(candidate, idx)
                    if isinstance(result, dict):
                        return result
                except (ValueError, RecursionError):
                    pass
                idx = candidate.find("{", idx + 1)
        raise ValueError("not a JSON object")

    def json(self, system, user, *, request_id=None, role=None):
        role = role or request_role(request_id)
        return self._request(system, user, role, request_id, parse_json=True)


def json_provider(config_path=None):
    """Adapt the raw text provider to build_project's request_id -> dict contract."""
    bot = OrchestratorCLIProvider(config_path)

    def generate(system, user, request_id=None):
        return bot.json(system, user, request_id=request_id)

    generate.name = bot.name
    return generate
