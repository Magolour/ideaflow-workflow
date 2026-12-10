"""Validation and persistence for the two IdeaFlow model clients."""
import json
import math
import os
import re
import shlex
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROLES = {
    "requirements": ("ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer"),
    "orchestrator": ("codegen", "deps", "spec_parse"),
}


def connection(value):
    if not isinstance(value, dict):
        raise ValueError("模型连接必须为对象")
    result = {}
    for field in ("base_url", "model", "api_key"):
        item = value.get(field)
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"缺少 {field}")
        result[field] = item.strip()
    endpoint = urlsplit(result["base_url"])
    if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment):
        raise ValueError("Base URL 必须是有效的模型服务地址")
    result["base_url"] = result["base_url"].rstrip("/")
    timeout = value.get("timeout", 120)
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise ValueError("超时须在 0 至 3600 秒之间")
    extra = value.get("extra_body", {})
    if not isinstance(extra, dict) or set(extra) & {"model", "messages", "api_key"}:
        raise ValueError("extra_body 格式或字段无效")
    return dict(result, timeout=timeout, extra_body=extra)


def cli_config(value):
    """Validate and normalize the portable argv and isolation options."""
    fields = {"command", "timeout_seconds", "max_retries", "isolated_workspace", "env_allowlist"}
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError("cli_config 必须为对象，且只能包含已声明字段")
    command = value.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    if (not isinstance(command, list) or not command
            or any(not isinstance(arg, str) or "\x00" in arg for arg in command)
            or not command[0].strip()):
        raise ValueError("cli_config.command 必须指定可执行命令")
    timeout = value.get("timeout_seconds", 180)
    retries = value.get("max_retries", 2)
    isolated = value.get("isolated_workspace", True)
    allowlist = value.get("env_allowlist", [])
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("cli_config.timeout_seconds 必须为正数")
    if type(retries) is not int or retries < 0:
        raise ValueError("cli_config.max_retries 必须为非负整数")
    if type(isolated) is not bool:
        raise ValueError("cli_config.isolated_workspace 必须为布尔值")
    if (not isinstance(allowlist, list)
            or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                   for name in allowlist)
            or len(set(allowlist)) != len(allowlist)):
        raise ValueError("cli_config.env_allowlist 必须为不重复的环境变量名列表")
    return dict(command=list(command), timeout_seconds=timeout, max_retries=retries,
                isolated_workspace=isolated, env_allowlist=list(allowlist))


def role_runtime(value):
    if not isinstance(value, dict):
        raise ValueError("角色运行配置必须为对象")
    mode = value.get("mode", "api")
    if mode == "api":
        return connection(value)
    if mode == "cli":
        return {"mode": mode, "cli_config": cli_config(value.get("cli_config"))}
    raise ValueError("mode 必须为 api 或 cli")


def runtime(value, module):
    if not isinstance(value, dict) or not isinstance(value.get("roles", {}), dict):
        raise ValueError("角色配置格式无效")
    roles = value.get("roles", {})
    if set(roles) - set(ROLES[module]):
        raise ValueError("未知角色")
    return {"default": connection(value["default"]) if value.get("default") else {},
            "roles": {role: connection(config) for role, config in roles.items()}}


def normalize(data, previous):
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list) or not isinstance(data.get("bindings"), dict):
        raise ValueError("需要 profiles 与 bindings")
    old = {p["id"]: p for p in previous}
    profiles = {}
    for row in data["profiles"]:
        if not isinstance(row, dict):
            raise ValueError("配置必须为对象")
        pid, name = row.get("id"), row.get("name")
        if not isinstance(pid, str) or not pid or pid in profiles or not isinstance(name, str) or not name.strip():
            raise ValueError("配置 ID 必须唯一且名称不能为空")
        values = dict(row)
        prior = old.get(pid, {})
        if values.get("mode", "api") == "api" and not values.get("api_key") and prior.get("api_key"):
            if str(values.get("base_url", "")).rstrip("/") != prior["base_url"]:
                raise ValueError("更换服务地址须重新输入 Key")
            values["api_key"] = prior["api_key"]
        profiles[pid] = dict(id=pid, name=name.strip(), **role_runtime(values))
    bindings = {}
    for module, roles in ROLES.items():
        group = data["bindings"].get(module, {})
        if not isinstance(group, dict) or set(group) - {"default", *roles}:
            raise ValueError("无效模块绑定")
        bindings[module] = {}
        for role in ("default", *roles):
            pid = group.get(role, "")
            if not isinstance(pid, str) or pid and pid not in profiles:
                raise ValueError("绑定引用的配置不存在")
            bindings[module][role] = pid
    return {"profiles": list(profiles.values()), "bindings": bindings}


def load(path, seed):
    if path.exists():
        return normalize(json.loads(path.read_text(encoding="utf-8")), [])
    data = {"profiles": [], "bindings": {}}
    if seed.is_file():
        env = {}
        for line in seed.read_text(encoding="utf-8-sig").splitlines():
            key, sep, val = line.partition("=")
            if sep:
                env[key.strip()] = val.strip().strip("\"'")
        if env.get("AI_API_KEY"):
            data["profiles"] = [dict(id="p-default", name="本地默认", api_key=env["AI_API_KEY"],
                                     model=env.get("AI_MODEL") or "deepseek-v4.1-flash-1017", base_url=env.get("AI_BASE_URL") or "https://api.openai.com/v1",
                                     timeout=float(env.get("AI_TIMEOUT") or 120),
                                     extra_body=json.loads(env.get("AI_EXTRA_BODY") or "{}"))]
            data["bindings"] = {m: {"default": "p-default"} for m in ROLES}
    data = normalize(data, [])
    if data["profiles"]:
        persist(path, data)
    return data


def persist(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)



def public(data):
    rows = []
    for profile in data["profiles"]:
        row = dict(profile)
        key = row.pop("api_key", "")
        masked = key[:5] + "..." + key[-4:] if len(key) > 12 else "••••" if key else ""
        row.update(has_key=bool(key), api_key_masked=masked)
        rows.append(row)
    return {"profiles": rows, "bindings": data["bindings"]}


def resolve(data, module, *, api_only=False):
    profiles = {p["id"]: p for p in data["profiles"]
                if not api_only or p.get("mode", "api") == "api"}
    group = data["bindings"][module]
    resolved = {role: role_runtime(profiles[group[role]])
                for role in ("default", *ROLES[module]) if group.get(role) in profiles}
    return {"default": resolved.pop("default", {}), "roles": resolved}

