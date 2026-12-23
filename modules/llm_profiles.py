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
    "requirements": (
        "ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer",
        "feature", "group-A", "group-B",
    ),
    "orchestrator": (
        "codegen", "deps", "spec_parse",
        "plan_review", "impact", "product_profile", "repair", "final_review",
    ),
}

CLI_PROTOCOLS = (
    "agy-jsonl",
    "codex-jsonl",
    "claude-jsonl",
    "gemini-jsonl",
    "workbuddy-jsonl",
    "qwen-jsonl",
    "opencode-jsonl",
    "json",
)

CLI_REASONING_EFFORTS = ("", "low", "medium", "high", "xhigh")

_LEGACY_REQ_CLI_ROLE_MAP = {
    "synth": "synthesizer",
}
_REQ_CLI_ROLES = ("ba", "user", "tech", "innovation", "risk", "skeptic", "synthesizer", "feature", "group-A", "group-B")
_ORCH_CLI_ROLES = ("spec_parse", "plan_review", "impact", "product_profile", "codegen", "repair", "final_review")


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
    """Validate and normalize the portable argv, protocol, and isolation options."""
    fields = {
        "command", "protocol", "model", "reasoning_effort", "instructions", "reuse_session",
        "timeout_seconds", "max_retries", "isolated_workspace", "env_allowlist",
    }
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError("cli_config 必须为对象，且只能包含已声明字段")
    command = value.get("command")
    if isinstance(command, str):
        command = shlex.split(command, posix=False)
        command = [arg.strip('"').strip("'") for arg in command if arg.strip()]
    if (not isinstance(command, list) or not command
            or any(not isinstance(arg, str) or "\x00" in arg for arg in command)
            or not command[0].strip()):
        raise ValueError("cli_config.command 必须指定可执行命令")
    protocol = value.get("protocol", "json")
    if not isinstance(protocol, str) or protocol not in CLI_PROTOCOLS:
        raise ValueError("cli_config.protocol 不受支持")
    model = value.get("model", "")
    reasoning_effort = value.get("reasoning_effort", "")
    instructions = value.get("instructions", "")
    reuse_session = value.get("reuse_session", False)
    if not isinstance(model, str) or "\x00" in model:
        raise ValueError("cli_config.model 必须为字符串")
    if not isinstance(reasoning_effort, str) or reasoning_effort not in ("", "none", "low", "medium", "high", "xhigh", "max"):
        raise ValueError("cli_config.reasoning_effort 不受支持")
    if not isinstance(instructions, str) or "\x00" in instructions:
        raise ValueError("cli_config.instructions 必须为字符串")
    if type(reuse_session) is not bool:
        raise ValueError("cli_config.reuse_session 必须为布尔值")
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
    result = dict(command=list(command), timeout_seconds=timeout, max_retries=retries,
                  isolated_workspace=isolated, env_allowlist=list(allowlist))
    if "protocol" in value or protocol != "json":
        result["protocol"] = protocol
    if "model" in value or model:
        result["model"] = model.strip()
    if "reasoning_effort" in value or reasoning_effort:
        result["reasoning_effort"] = reasoning_effort
    if "instructions" in value or instructions:
        result["instructions"] = instructions
    if "reuse_session" in value or reuse_session:
        result["reuse_session"] = reuse_session
    return result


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
    agentic = data.get("agentic_profile", "")
    if not isinstance(agentic, str):
        raise ValueError("agentic_profile 必须是配置 ID")
    if agentic:
        if agentic not in profiles:
            raise ValueError("agentic_profile 引用的配置不存在")
        if profiles[agentic].get("mode", "api") != "cli":
            raise ValueError("agentic_profile 必须选择 CLI Bot 配置")
    return {"profiles": list(profiles.values()), "bindings": bindings,
            "agentic_profile": agentic}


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
    return {"profiles": rows, "bindings": data["bindings"],
            "agentic_profile": data.get("agentic_profile", "")}


def resolve(data, module, *, api_only=False):
    profiles = {p["id"]: p for p in data["profiles"]
                if not api_only or p.get("mode", "api") == "api"}
    group = data["bindings"][module]
    resolved = {role: role_runtime(profiles[group[role]])
                for role in ("default", *ROLES[module]) if group.get(role) in profiles}
    return {"default": resolved.pop("default", {}), "roles": resolved}


def export_cli_config(data, existing=None):
    """Export mode='cli' profiles and role bindings into cli_agent's native JSON format."""
    cli_profiles = {p["id"]: p for p in data.get("profiles", []) if p.get("mode") == "cli"}
    if not cli_profiles:
        return None
    exported_profiles = {}
    for pid, p in cli_profiles.items():
        cfg = p["cli_config"]
        entry = {
            "label": p["name"],
            "command": list(cfg["command"]),
            "protocol": cfg.get("protocol", "json"),
            "timeout": float(cfg.get("timeout_seconds", 180)),
            "retries": min(3, max(0, int(cfg.get("max_retries", 1)))),
            "reuse_session": bool(cfg.get("reuse_session", False)),
        }
        if cfg.get("model"):
            entry["model"] = cfg["model"]
        if cfg.get("reasoning_effort"):
            entry["reasoning_effort"] = cfg["reasoning_effort"]
        if cfg.get("instructions"):
            entry["instructions"] = cfg["instructions"]
        exported_profiles[pid] = entry

    bindings = data.get("bindings", {})
    req_bind = bindings.get("requirements", {})
    orch_bind = bindings.get("orchestrator", {})

    # 选择默认 CLI profile：优先编排默认、再需求默认、否则第一个 CLI profile。
    default_pid = None
    for cand in (orch_bind.get("default"), req_bind.get("default"), *exported_profiles.keys()):
        if cand and cand in exported_profiles:
            default_pid = cand
            break

    roles_out = {}
    req_default = req_bind.get("default") if req_bind.get("default") in exported_profiles else None
    for role in ROLES["requirements"]:
        if role not in _REQ_CLI_ROLES:
            continue
        pid = req_bind.get(role)
        if pid in exported_profiles:
            roles_out[role] = {"profile": pid}
        elif req_default and req_default != default_pid:
            roles_out[role] = {"profile": req_default}

    orch_default = orch_bind.get("default") if orch_bind.get("default") in exported_profiles else None
    deps_pid = orch_bind.get("deps") if orch_bind.get("deps") in exported_profiles else None
    for role in _ORCH_CLI_ROLES:
        pid = orch_bind.get(role)
        if pid in exported_profiles:
            roles_out[role] = {"profile": pid}
        elif role == "spec_parse" and deps_pid:
            roles_out[role] = {"profile": deps_pid}
        elif orch_default and orch_default != default_pid:
            roles_out[role] = {"profile": orch_default}

    agentic = data.get("agentic_profile", "")
    if agentic not in exported_profiles:
        agentic = default_pid
    return {
        "default_profile": default_pid,
        "profiles": exported_profiles,
        "roles": roles_out,
        "agentic_profile": agentic,
    }


def import_cli_config_data(raw):
    """Convert an existing cli-config.local.json dict into (profiles, bindings) for seeding UI."""
    if not isinstance(raw, dict):
        return [], {}
    raw_profiles = raw.get("profiles")
    default_pid = raw.get("default_profile")
    if raw_profiles is None and isinstance(raw.get("default"), dict):
        default_pid = "default"
        raw_profiles = {"default": raw["default"]}
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        return [], {}
    profiles = []
    id_map = {}
    for pid, item in raw_profiles.items():
        if not isinstance(pid, str) or not pid.strip() or not isinstance(item, dict):
            continue
        cmd = item.get("command")
        if not isinstance(cmd, list) or not cmd:
            continue
        proto = item.get("protocol", "json")
        if proto not in CLI_PROTOCOLS:
            continue
        uid = pid if pid.startswith("cli-") else f"cli-{pid}"
        id_map[pid] = uid
        label = item.get("label") or pid
        cfg = {
            "command": list(cmd),
            "protocol": proto,
            "model": str(item.get("model") or ""),
            "reasoning_effort": str(item.get("reasoning_effort") or ""),
            "timeout_seconds": float(item.get("timeout", 180)),
            "max_retries": int(item.get("retries", 1)),
            "reuse_session": bool(item.get("reuse_session", False)),
        }
        if item.get("instructions"):
            cfg["instructions"] = str(item["instructions"])
        profiles.append({
            "id": uid,
            "name": str(label).strip() or uid,
            "mode": "cli",
            "cli_config": cli_config(cfg),
        })
    if not profiles:
        return [], {}
    bindings = {"requirements": {}, "orchestrator": {}}
    mapped_default = id_map.get(default_pid, profiles[0]["id"])
    bindings["requirements"]["default"] = mapped_default
    bindings["orchestrator"]["default"] = mapped_default
    raw_roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
    for rname, rcfg in raw_roles.items():
        if not isinstance(rcfg, dict):
            continue
        rpid = id_map.get(rcfg.get("profile"))
        if not rpid:
            continue
        req_role = _LEGACY_REQ_CLI_ROLE_MAP.get(rname, rname)
        if req_role in ROLES["requirements"]:
            bindings["requirements"][req_role] = rpid
        elif rname in ROLES["orchestrator"]:
            bindings["orchestrator"][rname] = rpid
    return profiles, bindings

