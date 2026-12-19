"""Role routing for the orchestrator. Transport and JSONL parsing belong to requirements."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys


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
        if role not in self.transport.ORCHESTRATOR_ROLES:
            raise CLIError("CLI_UNKNOWN_ROLE", role, "未知编排角色")
        profile = self.profiles[role]
        header = (f"role={role} request_id={request_id or role}\n"
                  "这是纯文本结构化输出任务：禁止调用工具、读写文件或执行命令，"
                  "只返回要求的 JSON 对象。\n")
        messages = [{"role": "system", "content": header + system},
                    {"role": "user", "content": user}]
        for attempt in range(profile.retries + 1):
            try:
                text, _ = self.transport.call_cli(profile, messages, stage=role,
                                                  role=role, temperature=0.2)
                return text
            except self.transport.ContractError as exc:
                if attempt < profile.retries and exc.code in {"CLI_BAD_OUTPUT", "CLI_TURN_FAILED"}:
                    continue
                # Never put untrusted CLI stdout/stderr or prompt text into the event log.
                detail = {"CLI_TIMEOUT": f"调用超时（{profile.timeout:g} 秒）",
                          "CLI_BAD_OUTPUT": f"输出不符合 {profile.protocol}",
                          "CLI_AUTH_REQUIRED": "请先登录对应 CLI",
                          "CLI_START_FAILED": "无法启动本地 CLI"}.get(exc.code, "CLI 调用失败")
                raise CLIError(exc.code, role, detail) from None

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
        profile = self.profiles.get(role) or self.profiles["default"]
        prompt = user
        last_text = ""
        for attempt in range(profile.retries + 1):
            text = self(system, prompt, role=role, request_id=request_id).strip()
            last_text = text
            try:
                return self._extract_json_object(text)
            except (ValueError, RecursionError):
                if attempt >= profile.retries:
                    break
                prompt = (
                    user
                    + f"\n\n上次回答无法解析为合法 JSON 对象（收到 {len(text)} 个字符）。"
                    "请只返回一个 JSON 对象，不要 Markdown、代码围栏或解释，"
                    "并严格满足上述字段要求。"
                )
        raise CLIError("CLI_BAD_JSON", role, "模型答复必须是 JSON 对象",
                       raw_output=last_text[:4000]) from None


def json_provider(config_path=None):
    """Adapt the raw text provider to build_project's request_id -> dict contract."""
    bot = OrchestratorCLIProvider(config_path)

    def generate(system, user, request_id=None):
        return bot.json(system, user, request_id=request_id)

    generate.name = bot.name
    return generate
