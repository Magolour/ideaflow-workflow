"""计划阶段：把已确认的设计规格（spec.json）转换为任务计划（plan.json）。

用法：
    py -3 plan_adapter.py spec.json --out output/plan_sample
    py -3 plan_adapter.py spec.json --out output/plan_sample --llm   # 调模型拆任务

两种模式：
- 默认：确定性映射，1 个模块 -> 1 个任务；
- --llm：把规格交给模型，拆出更细的任务清单（仍必须覆盖所有模块、依赖合法、无环）。
生成的 plan.json 可直接 POST 给编排器 /api/start。
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import llm_profiles
from codegen import target_path
from cli_provider import CLIError, backend_name, json_provider
from model_failure import (
    ProviderUnavailable,
    env_extra_body,
    format_bad_json_error,
    mark_disable_thinking,
    parse_chat_json_response,
    should_disable_thinking,
    supports_temperature,
)

_runtime_models = {"default": {}, "roles": {}}


def configure_models(payload):
    global _runtime_models
    _runtime_models = llm_profiles.runtime(payload, "orchestrator")


def role_config(role):
    config = _runtime_models
    return config["roles"].get(role) or config["default"]


FALLBACK_STATUS = {401, 403, 404, 408, 409, 429}


def _load_env() -> None:
    """独立运行时读取同目录 .env。"""
    env_file = Path(__file__).resolve().parent / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _model_candidates() -> list[str]:
    models = [item.strip() for item in os.getenv("AI_MODELS", "").split(",") if item.strip()]
    primary = os.getenv("AI_MODEL", "").strip()
    if primary and primary not in models:
        models.insert(0, primary)
    return models


def resolve_connection(role, fallback_url, candidates):
    configured = role_config(role)
    if configured:
        return dict(configured, candidates=[configured["model"]])
    return {
        "base_url": os.getenv("AI_BASE_URL", fallback_url).rstrip("/"),
        "api_key": os.getenv("AI_API_KEY") or os.getenv("DASHSCOPE_API_KEY") or "",
        "model": candidates[0] if candidates else "",
        "candidates": candidates,
        "timeout": float(os.getenv("AI_TIMEOUT", "90")),
        "extra_body": env_extra_body(),
    }


def chat_json(system: str, user: str) -> dict:
    """调用 OpenAI 兼容接口，返回 JSON；主模型不可用时按 AI_MODELS 切换。"""
    _load_env()
    config = resolve_connection("spec_parse", "https://api.openai.com/v1", _model_candidates())
    api_key = config["api_key"]
    if not api_key:
        raise RuntimeError("未配置 AI_API_KEY，无法调用模型")
    base_url = config["base_url"]
    timeout = config["timeout"]
    errors: list[str] = []
    for model in config["candidates"]:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
        }
        if supports_temperature(model):
            payload["temperature"] = 0.2
        payload.update(config.get("extra_body", {}))
        if should_disable_thinking(base_url, model, payload):
            payload["reasoning_effort"] = "none"
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace").replace(api_key, "••••")[:200]
            if exc.code in {401, 402, 403}:
                raise ProviderUnavailable('authentication' if exc.code != 402 else 'quota',
                                          f'模型接口 HTTP {exc.code}：{detail}') from None
            if exc.code in FALLBACK_STATUS or exc.code >= 500:
                errors.append(f"{model} HTTP {exc.code}: {detail}")
                continue
            raise RuntimeError(f"模型调用失败：{model} HTTP {exc.code} {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"{model} 不可达: {exc}")
            continue
        parsed, meta = parse_chat_json_response(body)
        if parsed is not None:
            return parsed
        if meta.get("thinking_truncated") and payload.get("reasoning_effort") != "none":
            retry_payload = {**payload, "reasoning_effort": "none"}
            retry_request = urllib.request.Request(
                f"{base_url}/chat/completions",
                data=json.dumps(retry_payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {api_key}"},
            )
            try:
                with urllib.request.urlopen(retry_request, timeout=timeout) as response:
                    retry_body = json.loads(response.read().decode("utf-8"))
                parsed, retry_meta = parse_chat_json_response(retry_body)
                if parsed is not None:
                    mark_disable_thinking(base_url, model)
                    return parsed
                meta = retry_meta
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
                pass
        raise RuntimeError(format_bad_json_error(meta))
    raise RuntimeError("所有模型均不可用：" + "；".join(errors))


def _now() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


MAX_PART_DAYS = 3.0
MIN_PART_DAYS = 0.5


# 触发拆分的最低阈值：接口数≥4 或 验收项≥4 或 写路径≥4，即使工期≤3d 也拆
SPLIT_MIN_INTERFACES = 4
SPLIT_MIN_ACCEPTANCE = 4
SPLIT_MIN_WRITE_PATHS = 4


def _split_parts(module: dict) -> list[dict]:
    """把一个模块拆成若干段，每段 ≤ 3 天，接口数均分。

    规则：
      - 工期 > 3d → 强制拆分（每段 ≤ 3d）
      - 接口 ≥ 4 → 按接口数均分（最多 4 段，每段 ≥ 0.5d）
      - 验收 ≥ 4 / 路径 ≥ 4 → 同理
      - 全部不满足 → 单段
    """
    total_days = float(module.get("estimate_days") or 1.0)
    interfaces = module.get("interfaces") or []
    acceptance = module.get("acceptance_items") or []
    write_paths = module.get("write_paths") or []

    # 硬约束：一个 code 任务只能落一个 .py；多个 .py 时按文件一段拆开，
    # 否则 codegen 会因 MULTI_PATH 静默回退，或多个任务覆写同一文件。
    py_paths = [str(path) for path in write_paths
                if str(path).lower().endswith(".py")]
    if len(py_paths) > 1:
        return _split_by_python_paths(interfaces, acceptance, write_paths, total_days)
    if len(py_paths) == 1:
        # 硬约束：单个 .py 源码文件只能归属唯一 code 任务；拆分会导致跨任务覆写同一 .py 并在 _prepare_write_paths 报冲突。
        return [_make_part("", interfaces, acceptance, write_paths, total_days)]

    MAX_PARTS = 4  # 最多拆 4 段，再多没意义
    PART_DAYS_MIN = 0.5
    PART_DAYS_MAX = 3.0

    big_by_days = total_days > PART_DAYS_MAX
    big_by_if = len(interfaces) >= 4
    big_by_ac = len(acceptance) >= 4
    big_by_path = len(write_paths) >= 4

    # 完全没触发 → 单段返回
    if not (big_by_days or big_by_if or big_by_ac or big_by_path):
        return [_make_part("", interfaces, acceptance, write_paths, total_days)]

    # 各维度各自建议的段数
    # 工期约束：每段 ≤ 3d
    parts_by_days = max(1, int((total_days + PART_DAYS_MAX - 0.1) / PART_DAYS_MAX))
    parts_by_days = min(parts_by_days, MAX_PARTS)

    # 接口约束：13 接口 → 4 段（每段 3-4 个），不是 13 段
    parts_by_if = max(1, min(MAX_PARTS, len(interfaces) // 3 + (1 if len(interfaces) % 3 else 0))) if big_by_if else 1
    parts_by_ac = max(1, min(MAX_PARTS, len(acceptance) // 3 + (1 if len(acceptance) % 3 else 0))) if big_by_ac else 1
    parts_by_path = max(1, min(MAX_PARTS, len(write_paths) // 3 + (1 if len(write_paths) % 3 else 0))) if big_by_path else 1

    # 组合：取所有触发条件里的最大值（接口多就多拆）
    all = [parts_by_days, parts_by_if, parts_by_ac, parts_by_path]
    needed = max(all)

    # 硬约束：工期强制拆分时不超 parts_by_days
    if big_by_days:
        needed = min(needed, parts_by_days)

    # 防碎：每段至少 0.5d
    if total_days / needed < PART_DAYS_MIN:
        needed = max(1, int(total_days / PART_DAYS_MIN))

    # 兜底：needed 必须 ≤ 接口总数（否则没东西切）
    if len(interfaces) >= needed:
        return _chunk_interfaces(interfaces, acceptance, write_paths, needed, total_days)
    if len(acceptance) >= needed:
        return _chunk_acceptance(interfaces, acceptance, write_paths, needed, total_days)
    if len(write_paths) >= needed:
        return _chunk_paths(interfaces, acceptance, write_paths, needed, total_days)
    if len(py_paths) == 1:
        # 只有一个源码文件且接口/验收不足，硬拆会让多个任务写同一个 .py。
        return [_make_part("", interfaces, acceptance, write_paths, total_days)]

    # 兜底：按工期均分，label 用阶段号
    return [{"label": f"阶段 {i + 1}", "interfaces": list(interfaces),
             "acceptance_items": list(acceptance), "write_paths": list(write_paths),
             "days": _distribute_days(total_days, needed, i)}
            for i in range(needed)]


def _split_by_python_paths(interfaces: list, acceptance: list, write_paths: list,
                           total_days: float) -> list[dict]:
    """多个 .py 时一文件一段：每段只绑定一个源码文件，非 .py 路径跟随第一段。"""
    py_paths = [str(path) for path in write_paths
                if str(path).lower().endswith(".py")]
    others = [str(path) for path in write_paths
              if not str(path).lower().endswith(".py")]
    parts = []
    for index, path in enumerate(py_paths):
        segment = [path] + (others if index == 0 else [])
        parts.append(_make_part(_interface_label([path]), interfaces, acceptance,
                                segment, _distribute_days(total_days, len(py_paths), index),
                                "paths"))
    return parts


def _prepare_write_paths(tasks: list[dict]) -> set[str]:
    """回填生成器落点，检查源码写入冲突，并返回回填过的任务编号。"""
    fallback_tasks: set[str] = set()
    owners: dict[str, list[str]] = {}
    for task in tasks:
        if str(task.get("kind") or "code") != "code":
            continue
        if not any(str(path).strip() for path in task.get("write_paths") or []):
            path = target_path(task)
            if not re.fullmatch(r"[\w][\w.-]*\.py", path):
                raise ValueError(f"任务编号无法生成安全的兜底文件名：{task['task_id']}")
            task["write_paths"] = [path]
            fallback_tasks.add(task["task_id"])
        py_paths = [str(path) for path in task.get("write_paths") or []
                    if str(path).lower().endswith(".py")]
        if len(py_paths) > 1:
            raise ValueError(
                f"任务 {task['task_id']} 绑定了多个源码文件：{'、'.join(py_paths)}")
        for path in py_paths:
            key = posixpath.normpath(path.replace("\\", "/")).casefold()
            owners.setdefault(key, []).append(task["task_id"])
    conflicts = {path: ids for path, ids in owners.items() if len(ids) > 1}
    if conflicts:
        detail = "；".join(f"{path} ← {'、'.join(ids)}" for path, ids in conflicts.items())
        raise ValueError(f"同一计划内跨任务写同一源码文件：{detail}")
    return fallback_tasks


def _make_part(label: str, interfaces: list, acceptance: list, write_paths: list,
               days: float, reason: str | None = None) -> dict:
    return {"label": label or "", "interfaces": list(interfaces),
            "acceptance_items": list(acceptance), "write_paths": list(write_paths),
            "days": float(days), "split_reason": reason}


def _chunk_interfaces(interfaces: list, acceptance: list, write_paths: list,
                      needed: int, total_days: float) -> list[dict]:
    """按接口数均分，验收项和写路径全复用。"""
    n = len(interfaces)
    chunk_size = max(1, (n + needed - 1) // needed)  # 向上取整
    parts = []
    for i in range(0, n, chunk_size):
        idx = len(parts)
        segment = interfaces[i:i + chunk_size]
        days = _distribute_days(total_days, needed, idx)
        label = _interface_label(segment)
        parts.append(_make_part(label, segment, acceptance, write_paths, days, "interfaces"))
    # 如果接口数不够填满 needed（比如 needed=4 但接口分成 3 段），最后一段兜底补
    while len(parts) < needed:
        days = _distribute_days(total_days, needed, len(parts))
        parts.append(_make_part(f"阶段 {len(parts) + 1}", [], acceptance, write_paths, days, "fallback"))
    return parts[:needed]


def _chunk_acceptance(interfaces: list, acceptance: list, write_paths: list,
                      needed: int, total_days: float) -> list[dict]:
    """按验收项均分，接口全复用。"""
    n = len(acceptance)
    chunk_size = max(1, (n + needed - 1) // needed)
    parts = []
    for i in range(0, n, chunk_size):
        idx = len(parts)
        segment = acceptance[i:i + chunk_size]
        days = _distribute_days(total_days, needed, idx)
        label = _interface_label(segment)
        parts.append(_make_part(label, interfaces, segment, write_paths, days, "acceptance"))
    return parts[:needed]


def _chunk_paths(interfaces: list, acceptance: list, write_paths: list,
                 needed: int, total_days: float) -> list[dict]:
    """按写路径均分。"""
    n = len(write_paths)
    chunk_size = max(1, (n + needed - 1) // needed)
    parts = []
    for i in range(0, n, chunk_size):
        idx = len(parts)
        segment = write_paths[i:i + chunk_size]
        days = _distribute_days(total_days, needed, idx)
        label = _interface_label(segment)
        parts.append(_make_part(label, interfaces, acceptance, segment, days, "paths"))
    return parts[:needed]


def _interface_label(items: list) -> str:
    if not items:
        return ""
    first = items[0]
    if isinstance(first, dict):
        name = first.get("name") or first.get("acceptance") or first
        return str(name)[:18]
    return str(first)[:18]


def _interface_acceptance(itf) -> str:
    """把 {name, caller, input, output} 接口描述转成可读验收项。"""
    if not isinstance(itf, dict):
        return str(itf)
    name = itf.get("name") or "接口"
    caller = itf.get("caller") or "调用方"
    output = itf.get("output") or "正确返回"
    return f"{caller} 调用 {name} → {output}"


def _distribute_days(total: float, count: int, index: int) -> float:
    """把 total 均匀分给 count 段，落在 [MIN_PART_DAYS, MAX_PART_DAYS]。"""
    if count <= 0:
        return min(MAX_PART_DAYS, max(MIN_PART_DAYS, total))
    base = total / count
    # 用 round 避免 1.33333333 这种浮点数尾巴
    base = round(base * 2) / 2
    base = min(MAX_PART_DAYS, max(MIN_PART_DAYS, base))
    # 最后一段吃掉剩余误差
    if index == count - 1:
        return round(total - base * (count - 1), 2)
    return base


# 测试任务与评审任务的固定估时（不参与粒度判定与工期守恒）
TEST_DAYS = 0.5
REVIEW_DAYS = 0.5

# 验收项命中这些词，视为涉及核心路径，需要额外评审
CORE_PATH_HINTS = ("核心", "core", "登录", "鉴权", "支付", "结算", "同步")


def _part_acceptance(part: dict, module: dict, index: int) -> list[str]:
    """给拆分段生成自己的验收项，不整份复制父任务。

    按接口拆 -> 用该段接口写验收项；按验收项拆 -> 用切片后的验收项；
    按路径拆 -> 用该段路径写；兜底段 -> 取模块验收项里对应的一条。
    """
    reason = part.get("split_reason")
    if reason == "acceptance":
        items = [str(item) for item in part.get("acceptance_items") or []]
        if items:
            return items

    if reason == "paths":
        paths = [str(path) for path in part.get("write_paths") or []]
        if paths:
            return [f"完成 {path} 的实现并通过单元自测" for path in paths]

    items: list[str] = []
    for itf in part.get("interfaces") or []:
        line = _interface_acceptance(itf)
        if line not in items:
            items.append(line)
    if items:
        # 按工期兜底拆时接口是整份复用的，用阶段号区分，避免各段验收项一字不差
        module_if_count = len(module.get("interfaces") or [])
        if reason != "interfaces" and module_if_count and len(items) == module_if_count:
            items = [f"阶段 {index + 1}：{line}" for line in items]
        return items

    for path in part.get("write_paths") or []:
        line = f"完成 {path} 的实现并通过单元自测"
        if line not in items:
            items.append(line)
    if items:
        return items

    module_items = [str(item) for item in module.get("acceptance_items") or []]
    if module_items:
        return [module_items[min(index, len(module_items) - 1)]]
    return [f"阶段 {index + 1} 功能验收通过"]


def _needs_review(task: dict, *, fallback_path: bool) -> bool:
    """保留人工节点、显式写路径和核心验收项的评审。"""
    if task.get("review_required") or (task.get("write_paths") and not fallback_path):
        return True
    text = " ".join(str(item) for item in task.get("acceptance_items") or [])
    return any(hint in text for hint in CORE_PATH_HINTS)


COMMAND_RE = re.compile(r"^\s*(?:cmd|command)\s*:\s*(.+?)\s*$", re.I)


def _strip_acceptance_command(task: dict) -> None:
    """验收项里的 cmd: 属于测试任务：从 code 任务摘掉，code 任务只留描述。

    留在 code 任务上的话，派发时就会先跑命令（文件还没生成），任务直接失败。
    """
    kept = []
    for item in task.get("acceptance_items") or []:
        if COMMAND_RE.match(str(item)):
            continue
        kept.append(item)
    task["acceptance_items"] = kept or [f"完成 {task.get('deliverable') or task['name']}"]


def _module_commands(spec: dict) -> dict[str, list[str]]:
    """规格模块验收项里写明的命令，按模块 ID 索引。

    命令以规格原文为准：模型规划时会把验收项改写一遍（加"全部通过"之类），
    改写后的命令跑不通，所以不从任务文案里取命令。
    """
    commands: dict[str, list[str]] = {}
    for module in spec.get("modules") or []:
        module_id = str(module.get("id") or "")
        if not module_id:
            continue
        found = [match.group(1) for item in module.get("acceptance_items") or []
                 if (match := COMMAND_RE.match(str(item)))]
        if found:
            commands[module_id] = found
    return commands


def default_test_command(task: dict) -> tuple[str | None, str | None]:
    """没有显式命令时，对唯一的 .py 产物做语法编译，让测试任务真跑一次。"""
    if "human" in str(task.get("suggested_role") or "ai"):
        return None, None
    paths = [str(path) for path in task.get("write_paths") or []
             if str(path).lower().endswith(".py")]
    if task.get("scope_kind") == "package" and paths and all(
            re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", p) and not p.startswith("-")
            and ".." not in p.split("/") for p in paths):
        return "python -B -m py_compile " + " ".join(paths), "Compile package sources"
    if len(paths) == 1:
        path = paths[0].replace("\\", "/")
        if (re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", path) and not path.startswith("-")
                and ".." not in path.split("/")):
            return f"python -B -m py_compile {path}", f"{path} 通过语法编译"
    return None, None


def _attach_test_review(tasks: list[dict], commands: dict[str, list[str]] | None = None,
                        *, fallback_tasks: set[str] | None = None) -> list[dict]:
    """给每个 code 任务追加测试任务 T{n}T，必要时再追加评审任务 T{n}R。

    测试任务带上真正执行的命令：规格里写明的 cmd: 优先，否则对单文件产物做语法编译；
    两者都没有时仍只记人工证据（交付为 unverified）。
    """
    result: list[dict] = []
    fallback_tasks = fallback_tasks or set()
    for task in tasks:
        task.setdefault("kind", "code")
        command = note = None
        if task.get("kind") == "code":
            _strip_acceptance_command(task)
            for ref in task.get("design_refs") or []:
                found = (commands or {}).get(str(ref)) or []
                if found:
                    command = found[0]
                    note = f"执行 {task['task_id']} 的验收命令并通过"
                    break
            if command is None:
                command, note = default_test_command(task)
        result.append(task)
        if task.get("kind") != "code":
            continue

        acceptance = [f"覆盖 {task['task_id']} 的全部验收项并通过"]
        if command:
            acceptance = [note, f"cmd: {command}"]

        test_id = f"{task['task_id']}T"
        result.append({
            "task_id": test_id,
            "name": f"测试：{task['name']}",
            "kind": "test",
            "deliverable": f"{task['name']} 的测试用例与执行记录",
            "acceptance_items": acceptance,
            "suggested_role": task.get("suggested_role") or "ai",
            "priority": task.get("priority") or "high",
            "requirement_refs": list(task.get("requirement_refs") or []),
            "design_refs": list(task.get("design_refs") or []),
            "depends_on": [task["task_id"]],
            "write_paths": [],
            "review_required": False,
            "estimate_days": TEST_DAYS,
        })

        if not _needs_review(task, fallback_path=task["task_id"] in fallback_tasks):
            continue
        result.append({
            "task_id": f"{task['task_id']}R",
            "name": f"评审：{task['name']}",
            "kind": "review",
            "deliverable": f"{task['name']} 的评审结论",
            "acceptance_items": [f"评审 {task['task_id']} 的实现与测试记录并留痕"],
            "suggested_role": task.get("suggested_role") or "ai",
            "priority": task.get("priority") or "high",
            "requirement_refs": list(task.get("requirement_refs") or []),
            "design_refs": list(task.get("design_refs") or []),
            "depends_on": [test_id],
            "write_paths": [],
            "review_required": False,
            "estimate_days": REVIEW_DAYS,
        })
    return result


def _require_spec_hash(spec: dict) -> str:
    value = str(spec.get("hash") or "").strip()
    if not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", value):
        raise ValueError("设计规格缺少有效内容哈希，不能生成计划或使用全零占位")
    return value


def _package_plan(spec, plan_id, max_parallel, created_at, with_tests):
    import scaffold_contract

    scaffold = scaffold_contract.build_scaffold_contract(spec)
    mapping = _module_task_map(spec)
    compiled = {m["module_id"].removeprefix("MOD-"): m for m in scaffold["modules"]}
    tasks = []
    for raw in spec["modules"]:
        key = raw["id"]
        module = compiled[key]
        paths = module.get("owned_paths") or [module["file_path"]]
        days = float(raw.get("estimate_days", 1))
        if not 0 < days <= 3:
            raise ValueError("TASK_ESTIMATE_EXCEEDED: " + key)
        deps = set(raw.get("depends_on", []))
        deps.update(ref.removeprefix("MOD-") for ref in module["allowed_imports"])
        if not deps <= mapping.keys():
            raise ValueError("UNKNOWN_DEPENDENCY: " + key)
        items = list(raw.get("acceptance_items") or [])
        for interface in raw.get("interfaces") or []:
            if isinstance(interface, dict):
                items.append(_interface_acceptance(interface))
        role = raw.get("suggested_role") or "ai"
        task = dict(task_id=mapping[key], kind="code", name=raw["name"],
                    deliverable=raw.get("deliverable") or module["responsibility"],
                    acceptance_items=list(dict.fromkeys(items or module["acceptance_ids"])),
                    suggested_role=role, priority="high", review_required="human" in role,
                    requirement_refs=list(module["requirement_ids"]), design_refs=[key],
                    depends_on=sorted(mapping[d] for d in deps), estimate_days=days,
                    scope_kind=module.get("scope_kind", "file"),
                    owned_paths=list(paths), write_paths=list(paths))
        for field in ("package_root", "test_paths", "max_files", "allowed_extensions",
                      "public_submodules", "shared_layer"):
            if field in module:
                task[field] = module[field]
        tasks.append(task)
    if _has_cycle(tasks):
        raise ValueError("PACKAGE_CYCLE")
    return dict(plan_id=plan_id or "PLAN-" + spec["spec_id"], version=1,
                spec_ref=dict(spec_id=spec["spec_id"], version=spec["version"],
                              hash=_require_spec_hash(spec)),
                layout_mode="package", max_parallel=max_parallel,
                tasks=_attach_test_review(tasks, _module_commands(spec)) if with_tests else tasks,
                status="draft", created_at=created_at or _now())


def plan_from_spec(spec: dict, *, plan_id: str | None = None,
                   max_parallel: int = 2, created_at: str | None = None,
                   with_test_tasks: bool = True) -> dict:
    """spec.json -> plan.json。

    做确定性映射 + 模块内拆分：estimate_days > 3 的模块按接口/验收项/写路径/工期上限拆。
    默认为 code 追加 T{n}T 测试任务，并按条件追加 T{n}R 评审任务；传 False 可关闭。
    """
    import stage_context
    stage_context.validate_spec_delivery(spec)
    modules = spec.get("modules") or []
    if not modules:
        raise ValueError("设计规格没有 modules，无法生成计划")
    spec_id = spec.get("spec_id")
    version = spec.get("version")
    if not spec_id or not isinstance(version, int):
        raise ValueError("设计规格缺少 spec_id 或 version")
    _require_spec_hash(spec)

    if spec.get("layout_mode") == "package":
        return _package_plan(spec, plan_id, max_parallel, created_at, with_test_tasks)

    tasks = []
    # module_id -> [task_id, ...]，用于跨模块依赖取最后一段
    module_task_map: dict[str, list[str]] = {}
    next_idx = 1

    for module in modules:
        module_id = module.get("id")
        if module_id:
            module_task_map[module_id] = []

    for m_idx, module in enumerate(modules):
        name = module.get("name") or f"模块 {m_idx + 1}"
        role = module.get("suggested_role") or "ai"
        module_id = module.get("id")
        parts = _split_parts(module)
        part_days = [p["days"] for p in parts]

        # 模块外依赖：每个新段依赖被依赖模块的最后一段
        outer_deps = []
        for ref in module.get("depends_on") or []:
            if ref not in module_task_map:
                raise ValueError(f"模块 {module_id or name} 依赖了不存在的模块：{ref}")
            segs = module_task_map[ref]
            if segs:
                outer_deps.append(segs[-1])

        split = len(parts) > 1
        module_task_ids = []
        for p_idx, part in enumerate(parts):
            task_id = f"T{next_idx}"
            next_idx += 1
            module_task_ids.append(task_id)

            # 第一段依赖模块外依赖；后续段依赖前一段
            deps = list(outer_deps) if p_idx == 0 else [module_task_ids[p_idx - 1]]

            if split:
                label = part.get("label") or f"阶段 {p_idx + 1}"
                task_name = f"{name} · {label}"
                acceptance = _part_acceptance(part, module, p_idx)
            else:
                task_name = name
                acceptance = list(part.get("acceptance_items") or [])
                for itf in part.get("interfaces") or []:
                    if not isinstance(itf, dict):
                        continue
                    line = _interface_acceptance(itf)
                    if line not in acceptance:
                        acceptance.append(line)
                if not acceptance:
                    acceptance = list(module.get("acceptance_items") or ["验收通过"])

            # 写路径：每段带上自己拆分的路径，没有就兜底模块路径
            write_paths = list(part.get("write_paths") or module.get("write_paths") or [])

            task = {
                "task_id": task_id,
                "name": task_name,
                "deliverable": module.get("deliverable") or f"{name}交付物",
                "acceptance_items": acceptance,
                "suggested_role": role,
                "priority": "high",
                "requirement_refs": list(module.get("requirement_ids") or []),
                "design_refs": [module_id] if module_id else [],
                "depends_on": deps,
                "write_paths": write_paths,
                "review_required": "human" in role,
                "estimate_days": float(part["days"]),
            }
            tasks.append(task)
            if module_id:
                module_task_map[module_id].append(task_id)

    fallback_tasks = _prepare_write_paths(tasks)
    return {
        "plan_id": plan_id or f"PLAN-{spec_id}",
        "version": 1,
        "spec_ref": {
            "spec_id": spec_id,
            "version": version,
            "hash": _require_spec_hash(spec),
        },
        "max_parallel": max_parallel,
        "tasks": (_attach_test_review(tasks, _module_commands(spec), fallback_tasks=fallback_tasks)
                  if with_test_tasks else tasks),
        "status": "draft",
        "created_at": created_at or _now(),
    }


PLAN_SYSTEM_PROMPT = (
    "你是软件项目计划专家。把设计规格拆成可执行任务清单，只输出一个 JSON 对象。"
    "必须覆盖规格里的每一个模块：每个模块至少被一个任务的 design_refs 引用。"
    "任务要可独立执行、颗粒度适中，单个任务 0.5~3 天。"
    "根任务的 depends_on 为空数组；依赖只能引用同一份输出里已经存在的 task_id，"
    "不能自依赖、不能成环。"
)


class PlanValidationError(ValueError):
    """一次收集全部可独立校验的计划字段错误，供定向修复使用。"""

    def __init__(self, errors):
        self.errors = [str(item) for item in errors if str(item).strip()] or ["计划校验失败"]
        super().__init__("；".join(self.errors))


def _module_task_map(spec: dict) -> dict[str, str]:
    """CLI 路径由程序固定 模块 ID -> 任务编号，模型不能自由改号或增删任务。"""
    mapping: dict[str, str] = {}
    errors: list[str] = []
    for index, module in enumerate(spec.get("modules") or [], 1):
        module_id = str(module.get("id") or "").strip()
        if not module_id:
            errors.append(f"规格 modules[{index}] 缺少模块 id，无法建立任务身份")
            continue
        if module_id in mapping:
            errors.append(f"规格模块 id 重复：{module_id}")
            continue
        mapping[module_id] = f"T{len(mapping) + 1}"
    if errors:
        raise PlanValidationError(errors)
    return mapping


def _module_dependencies(spec: dict, mapping: dict[str, str]) -> dict[str, list[str]]:
    """把已冻结的模块依赖转换为映射后的任务依赖。"""
    result: dict[str, list[str]] = {}
    errors: list[str] = []
    for module in spec.get("modules") or []:
        module_id = str(module.get("id") or "")
        mapped: list[str] = []
        for ref in module.get("depends_on") or []:
            ref = str(ref)
            if ref not in mapping:
                errors.append(f"模块 {module_id} 依赖了不存在的模块：{ref}")
                continue
            if mapping[ref] not in mapped:
                mapped.append(mapping[ref])
        result[module_id] = mapped
    if errors:
        raise PlanValidationError(errors)
    return result


def _example_task(task_id: str, module: dict, deps: list[str]) -> dict:
    estimate = module.get("estimate_days")
    estimate = float(estimate) if isinstance(estimate, (int, float)) and estimate > 0 else 1.0
    return {
        "task_id": task_id,
        "name": str(module.get("name") or task_id),
        "deliverable": str(module.get("deliverable") or f"{module.get('name') or task_id}交付物"),
        "acceptance_items": list(module.get("acceptance_items") or ["验收通过"])[:2],
        "requirement_refs": [str(r) for r in module.get("requirement_ids") or []][:2],
        "design_refs": [str(module.get("id") or "")],
        "depends_on": list(deps),
        "write_paths": [str(p) for p in module.get("write_paths") or []][:1],
        "suggested_role": str(module.get("suggested_role") or "ai"),
        "priority": "high",
        "estimate_days": min(3.0, max(0.5, estimate)),
    }


def _plan_example(spec: dict, *, cli: bool, mapping: dict[str, str] | None = None,
                  module_deps: dict[str, list[str]] | None = None) -> str:
    modules = list(spec.get("modules") or [])
    if not modules:
        return '{"tasks":[]}'
    if cli:
        first = modules[0]
        first_id = mapping.get(str(first.get("id") or ""), "T1") if mapping else "T1"
        tasks = [_example_task(first_id, first,
                               (module_deps or {}).get(str(first.get("id") or ""), []))]
        if len(modules) > 1:
            second = modules[1]
            second_id = mapping.get(str(second.get("id") or ""), "T2") if mapping else "T2"
            deps = list((module_deps or {}).get(str(second.get("id") or ""), []))
            tasks.append(_example_task(second_id, second, deps))
        return json.dumps({"tasks": tasks}, ensure_ascii=False)
    first = modules[0]
    tasks = [_example_task("T1", first, [])]
    second_module = modules[1] if len(modules) > 1 else first
    tasks.append(_example_task("T2", second_module, ["T1"]))
    return json.dumps({"tasks": tasks}, ensure_ascii=False)


def _task_payload(spec: dict) -> dict:
    modules = []
    for module in spec.get("modules") or []:
        modules.append({
            "id": module.get("id"),
            "name": module.get("name"),
            "responsibility": module.get("responsibility"),
            "requirement_ids": module.get("requirement_ids") or [],
            "interfaces": module.get("interfaces") or [],
            "acceptance_items": module.get("acceptance_items") or [],
            "depends_on": module.get("depends_on") or [],
            "write_paths": module.get("write_paths") or [],
            "estimate_days": module.get("estimate_days"),
        })
    return {
        "spec_id": spec.get("spec_id"),
        "version": spec.get("version"),
        "architecture": spec.get("architecture"),
        "decisions": [{"id": d.get("id"), "choice": d.get("choice")}
                      for d in spec.get("decisions") or []],
        "modules": modules,
    }


def _has_cycle(tasks: list[dict]) -> bool:
    graph = {task["task_id"]: list(task["depends_on"]) for task in tasks}
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        if any(visit(dep) for dep in graph.get(node, [])):
            return True
        state[node] = 2
        return False

    return any(visit(node) for node in graph)


def _spec_requirement_ids(spec: dict) -> set[str]:
    ids: set[str] = set()
    for module in spec.get("modules") or []:
        ids.update(module.get("requirement_ids") or [])
    for row in spec.get("mapping") or []:
        if row.get("requirement_id"):
            ids.add(row["requirement_id"])
    for item in spec.get("acceptance") or []:
        if item.get("requirement_id"):
            ids.add(item["requirement_id"])
    return {str(value) for value in ids if value}


def _budget_days(spec: dict) -> float | None:
    effort = spec.get("effort") or {}
    for key in ("commit_days", "expected_total"):
        value = effort.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
    module_total = sum(float(module.get("estimate_days") or 0)
                       for module in spec.get("modules") or [])
    return module_total or None


def _module_info(spec: dict) -> tuple[dict[str, list[str]], dict[str, str]]:
    requirements: dict[str, list[str]] = {}
    roles: dict[str, str] = {}
    for module in spec.get("modules") or []:
        module_id = module.get("id")
        if not module_id:
            continue
        requirements[module_id] = [str(r) for r in module.get("requirement_ids") or []]
        roles[module_id] = str(module.get("suggested_role") or "ai")
    return requirements, roles


def _validate_plan_tasks(data: dict, spec: dict, *, cli: bool = False,
                         mapping: dict[str, str] | None = None,
                         module_deps: dict[str, list[str]] | None = None) -> list[dict]:
    """校验模型计划并一次汇总所有字段错误；合法时返回规范化任务。"""
    raw_tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise PlanValidationError(["模型没有返回 tasks 数组"])
    errors: list[str] = []
    modules = [module for module in spec.get("modules") or []
               if module.get("id")]
    module_requirements, module_roles = _module_info(spec)
    module_ids = set(module_roles)
    requirement_ids = _spec_requirement_ids(spec)
    expected_ids = [mapping[str(module["id"])] for module in modules] if cli and mapping else []
    expected_modules = [str(module["id"]) for module in modules] if cli else []

    known: set[str] = set()
    parsed: list[tuple[int, dict, str]] = []
    duplicate_ids = False
    for index, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            errors.append(f"tasks[{index}] 必须是对象")
            continue
        task_id = str(item.get("task_id") or f"T{index + 1}").strip()
        if not task_id:
            errors.append(f"tasks[{index}] 缺少 task_id")
        if task_id in known:
            errors.append(f"任务号重复：{task_id}")
            duplicate_ids = True
        known.add(task_id)
        parsed.append((index, item, task_id))

    if (cli and not duplicate_ids and expected_ids
            and len(parsed) == len(expected_ids) and known == set(expected_ids)):
        if [tid for _, _, tid in parsed] != expected_ids:
            by_id = {tid: item for _, item, tid in parsed}
            parsed = [(idx, by_id[tid], tid) for idx, tid in enumerate(expected_ids)]

    if cli:
        if len(raw_tasks) != len(modules):
            errors.append(
                f"CLI 计划要求每个模块恰好一个编码任务，应为 {len(modules)} 个"
                f"（{'、'.join(expected_ids)}），实际 {len(raw_tasks)} 个")
        seen_modules: set[str] = set()
        for index, item, task_id in parsed:
            position_expected = expected_ids[index] if index < len(expected_ids) else ""
            if position_expected and task_id != position_expected:
                errors.append(
                    f"tasks[{index}] 的 task_id 应为 {position_expected}，"
                    f"不能自由改为 {task_id}")
            design_refs = [str(ref) for ref in item.get("design_refs") or []]
            expected_module = expected_modules[index] if index < len(expected_modules) else ""
            if expected_module:
                if design_refs != [expected_module]:
                    errors.append(
                        f"{task_id} 的 design_refs 必须且只能为 [\"{expected_module}\"]，"
                        f"实际为 {design_refs}")
                if expected_module in seen_modules:
                    errors.append(f"模块 {expected_module} 被多个任务重复绑定")
                seen_modules.add(expected_module)
            elif design_refs:
                errors.append(f"{task_id} 超出规格模块数量，不能凭空增加任务")
            if item.get("kind") and str(item.get("kind")) != "code":
                errors.append(f"{task_id} 必须是编码任务，不得生成测试或评审任务")
        missing = [mid for mid in expected_modules if mid not in seen_modules]
        for mid in missing:
            errors.append(f"模块 {mid} 没有被唯一任务覆盖")

    tasks: list[dict] = []
    depends_by_id: dict[str, list[str]] = {}
    task_module_refs: dict[str, list[str]] = {}
    for index, item, task_id in parsed:
        design_refs = [str(ref) for ref in item.get("design_refs") or []]
        if not design_refs:
            errors.append(f"{task_id} 缺少 design_refs")
        unknown = [ref for ref in design_refs if ref not in module_ids]
        if unknown:
            errors.append(f"{task_id} 的 design_refs 必须引用规格模块，非法：{unknown}")
        name = str(item.get("name") or "").strip()
        if not name:
            errors.append(f"{task_id} 缺少 name")
        depends_on = [str(dep) for dep in item.get("depends_on") or []]
        for dep in depends_on:
            if dep == task_id:
                errors.append(f"{task_id} 自依赖")
            elif dep not in known:
                errors.append(f"{task_id} 依赖了不存在的任务 {dep}")
        if len(depends_on) != len(set(depends_on)):
            errors.append(f"{task_id} 的 depends_on 有重复项")
        days = item.get("estimate_days")
        if not isinstance(days, (int, float)) or days <= 0 or days > 3:
            errors.append(f"{task_id} 的 estimate_days 必须在 (0, 3] 之间")
            days = 0.5
        requirement_refs = [str(ref) for ref in item.get("requirement_refs") or []]
        if not requirement_refs:
            for ref in design_refs:
                requirement_refs.extend(module_requirements.get(ref, []))
        illegal = [ref for ref in requirement_refs if ref not in requirement_ids]
        if illegal:
            errors.append(f"{task_id} 引用了规格里不存在的需求：{illegal}")
        roles = {module_roles[ref] for ref in design_refs if ref in module_roles}
        role = "human" if "human" in roles else "ai"
        frozen: set[str] = set()
        if cli and mapping and module_deps is not None:
            for ref in design_refs:
                frozen.update(module_deps.get(ref, []))
            for required in sorted(frozen):
                if required != task_id and required not in depends_on:
                    errors.append(
                        f"{task_id} 必须保留冻结模块依赖 {required}"
                        f"（模块 {','.join(design_refs)} 依赖其前置模块）")
            for dep in depends_on:
                if dep in frozen or dep == task_id:
                    continue
                if dep in known and not str(item.get("dependency_reason") or "").strip():
                    errors.append(
                        f"{task_id} 增加额外依赖 {dep} 必须在 dependency_reason 说明依据")
        depends_by_id[task_id] = [dep for dep in depends_on if dep in known and dep != task_id]
        task_module_refs[task_id] = design_refs
        tasks.append({
            "task_id": task_id,
            "name": name,
            "deliverable": str(item.get("deliverable") or f"{name}交付物"),
            "acceptance_items": list(item.get("acceptance_items") or ["验收通过"]),
            "suggested_role": role,
            "priority": str(item.get("priority") or "high"),
            "requirement_refs": requirement_refs,
            "design_refs": design_refs,
            "depends_on": depends_on,
            "write_paths": list(item.get("write_paths") or []),
            "review_required": role == "human",
            "estimate_days": float(days),
        })

    graph_tasks = [{"task_id": task_id, "depends_on": deps}
                   for task_id, deps in depends_by_id.items()]
    if not duplicate_ids and _has_cycle(graph_tasks):
        errors.append("任务依赖存在环")

    if not cli:
        covered = {ref for task in tasks for ref in task["design_refs"]}
        missing = sorted(module_ids - covered)
        if missing:
            errors.append(f"以下模块没有被任何任务覆盖：{', '.join(missing)}")

        def closure(task_id: str, seen: set[str] | None = None) -> set[str]:
            seen = set() if seen is None else seen
            for dep in depends_by_id.get(task_id, []):
                if dep in seen:
                    continue
                seen.add(dep)
                closure(dep, seen)
            return seen

        module_map = {str(module["id"]): [str(ref) for ref in module.get("depends_on") or []]
                      for module in modules}
        for task in tasks:
            reachable = closure(task["task_id"])
            reachable_modules = {ref for dep in reachable
                                 for ref in task_module_refs.get(dep, [])}
            for ref in task["design_refs"]:
                for prereq in module_map.get(ref, []):
                    if prereq in module_ids and prereq not in reachable_modules:
                        errors.append(
                            f"{task['task_id']} 引用模块 {ref}（依赖 {prereq}），"
                            f"但任务依赖里没有覆盖前置模块 {prereq}")

    total_days = sum(task["estimate_days"] for task in tasks)
    budget = _budget_days(spec)
    if budget and total_days > budget * 1.05:
        errors.append(f"任务总工期 {total_days} 天超过规格预算 {budget} 天")

    if errors:
        raise PlanValidationError(errors)
    return tasks


def _plan_rules(spec: dict, *, cli: bool, mapping: dict[str, str] | None = None,
                module_deps: dict[str, list[str]] | None = None) -> tuple[str, str]:
    """返回 (系统规则, 用户请求)；示例中的所有依赖都能在同一份示例中找到。"""
    budget = _budget_days(spec)
    budget_text = f"；所有任务 estimate_days 之和不得超过规格预算 {budget} 天" if budget else ""
    example = _plan_example(spec, cli=cli, mapping=mapping, module_deps=module_deps)
    if cli:
        mapping_text = "、".join(f"{mid}→{tid}" for mid, tid in (mapping or {}).items())
        deps_rows = []
        for mid, deps in (module_deps or {}).items():
            if deps:
                deps_rows.append(f"{mapping.get(mid, mid)}({mid})→{'、'.join(deps)}")
        frozen_text = "；".join(deps_rows) or "无"
        rules = (
            "只输出一个 JSON 对象。"
            f"任务身份由程序固定（模块→任务）：{mapping_text or '无'}。"
            "每个模块恰好一个编码任务，必须按上述模块顺序编号 T1、T2…；"
            "design_refs 必须且只能引用对应模块 id；不得增删任务、改编号、漏模块、"
            "重复绑定模块或生成测试/评审任务。"
            f"已冻结的模块依赖必须保留：{frozen_text}。"
            "允许补充额外依赖，但只能引用已存在任务，并在该任务里写 dependency_reason 说明依据；"
            "不得删除已冻结依赖、不得自依赖或成环、不得为满足未知依赖凭空增加占位任务。"
            "根任务 depends_on 为空数组。"
            f"格式示例（与本次规格模块一致）：{example}。"
            "每个任务 estimate_days 必须在 0.5~3 天内（若规格模块估时超过 3 天，单任务 estimate_days 封顶填 3）；requirement_refs 只能使用规格里出现过的编号；"
            "不得增加规格没有的需求或功能；"
            f"不要输出解释{budget_text}。"
        )
        return PLAN_SYSTEM_PROMPT, rules + "\n规格：" + json.dumps(
            _task_payload(spec), ensure_ascii=False)
    rules = (
        "只输出一个 JSON 对象。"
        "任务数 8~20；每个任务 0.5~3 天；design_refs 必须使用规格里的模块 id；"
        "requirement_refs 只能使用规格里出现过的编号；不得增加规格没有的需求或功能；"
        "suggested_role 必须取所引用模块的角色，模块是 ai 就用 ai；"
        "根任务 depends_on 为空数组；有依赖时只能引用已存在 task_id，"
        "补充额外依赖需在该任务里写 dependency_reason 说明依据，不得自依赖或成环；"
        f"格式示例：{example}。"
        f"不要输出解释{budget_text}。"
    )
    return PLAN_SYSTEM_PROMPT, rules + "\n规格：" + json.dumps(
        _task_payload(spec), ensure_ascii=False)


def _plan_repair_prompt(*, original_output, errors: list[str], spec: dict,
                        mapping: dict[str, str] | None = None,
                        module_deps: dict[str, list[str]] | None = None,
                        cli: bool = False) -> str:
    valid_ids = ("、".join(f"{mid}→{tid}" for mid, tid in (mapping or {}).items())
                 if cli and mapping else "仅可引用原计划里已存在的 task_id")
    payload = {
        "spec_ref": {
            "spec_id": spec.get("spec_id"),
            "version": spec.get("version"),
            "hash": _require_spec_hash(spec),
        },
        "valid_task_ids": valid_ids,
        "field_errors": errors,
    }
    if cli and mapping and module_deps:
        payload["frozen_dependencies"] = {
            mapping[mid]: list(deps)
            for mid, deps in module_deps.items()
            if mid in mapping and deps
        }
    return (
        "上一次计划未通过校验。只修正 field_errors 指出的字段，"
        "其他有效字段与原计划保持完全一致；保留所有已冻结的 frozen_dependencies 与其他任务已正确的 depends_on/design_refs，不要调换任务依赖关系；"
        "不得删除未知依赖制造通过，"
        "不得为消除未知引用凭空增加占位任务。\n"
        "来源规格与错误："
        + json.dumps(payload, ensure_ascii=False)
        + "\n原计划："
        + json.dumps(original_output, ensure_ascii=False)
        + "\n只输出修正后的完整 JSON 对象 {\"tasks\":[...]}，不要解释。"
    )


def plan_from_spec_llm(spec: dict, *, plan_id: str | None = None,
                       max_parallel: int = 2,
                       with_test_tasks: bool = True, backend=None, provider=None,
                       attempt_log: list[dict] | None = None) -> dict:
    """API 失败保留确定性回退，显式 CLI 路由失败时返回结构化错误。

    每次实际模型请求都会写入 attempt_log（候选计划、校验错误、输入输出长度、耗时）。
    """
    import stage_context
    stage_context.validate_spec_delivery(spec)
    modules = spec.get("modules") or []
    spec_id = spec.get("spec_id")
    version = spec.get("version")
    if not modules:
        raise ValueError("设计规格没有 modules，无法生成计划")
    if not spec_id or not isinstance(version, int):
        raise ValueError("设计规格缺少 spec_id 或 version")
    spec_hash = _require_spec_hash(spec)
    if spec.get("layout_mode") == "package":
        return _package_plan(spec, plan_id, max_parallel, None, with_test_tasks)
    if provider is None and backend_name(backend) == "cli":
        provider = json_provider()
    cli_mode = provider is not None
    mapping = _module_task_map(spec) if cli_mode else None
    module_deps = _module_dependencies(spec, mapping) if cli_mode and mapping else None

    system, user = _plan_rules(spec, cli=cli_mode, mapping=mapping, module_deps=module_deps)
    attempts = attempt_log if attempt_log is not None else []
    last_errors: list[str] = []
    last_output = None
    for attempt in range(1, 3):
        started_at = _now()
        started = time.perf_counter()
        prompt = user
        if attempt == 2 and last_errors:
            prompt = (PLAN_SYSTEM_PROMPT + "\n" + _plan_repair_prompt(
                original_output=last_output, errors=last_errors, spec=spec,
                mapping=mapping, module_deps=module_deps, cli=cli_mode))
        record = {
            "attempt": attempt,
            "kind": "initial" if attempt == 1 else "repair",
            "started_at": started_at,
            "prompt_chars": len(prompt),
            "input_chars": len(PLAN_SYSTEM_PROMPT) + len(prompt),
        }
        data = None
        try:
            data = (provider(PLAN_SYSTEM_PROMPT, prompt, request_id="spec_parse")
                    if provider else chat_json(PLAN_SYSTEM_PROMPT, prompt))
            record["output_chars"] = len(json.dumps(data, ensure_ascii=False, default=str))
            record["candidate"] = data
            tasks = _validate_plan_tasks(data, spec, cli=cli_mode, mapping=mapping,
                                         module_deps=module_deps)
            if cli_mode and [t["design_refs"] for t in tasks] != [
                    [str(module["id"])] for module in modules]:
                raise PlanValidationError(["CLI 计划必须按规格顺序覆盖每个模块一次"])
            fallback_tasks = _prepare_write_paths(tasks)
            record.update({"status": "ok", "errors": [],
                           "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                           "finished_at": _now()})
            attempts.append(record)
            return {
                "plan_id": plan_id or f"PLAN-{spec_id}",
                "version": 1,
                "spec_ref": {
                    "spec_id": spec_id,
                    "version": version,
                    "hash": spec_hash,
                },
                "max_parallel": max_parallel,
                "tasks": (_attach_test_review(tasks, _module_commands(spec),
                                              fallback_tasks=fallback_tasks)
                          if with_test_tasks else tasks),
                "status": "draft",
                "created_at": _now(),
            }
        except CLIError as exc:
            record.update({"status": "provider_error", "errors": [str(exc)],
                           "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                           "finished_at": _now()})
            attempts.append(record)
            raise
        except PlanValidationError as exc:
            last_errors = list(exc.errors)
            last_output = data
            record.update({"status": "invalid", "errors": last_errors,
                           "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                           "finished_at": _now()})
            attempts.append(record)
        except (ValueError, KeyError, TypeError, RuntimeError, AttributeError) as exc:
            last_errors = [f"{type(exc).__name__}: {exc}"]
            last_output = data if data is not None else last_output
            record.update({"status": "invalid", "errors": last_errors,
                           "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                           "finished_at": _now()})
            attempts.append(record)
    if cli_mode:
        raise CLIError("CLI_INVALID_PLAN", "spec_parse", "；".join(last_errors))
    print(f"[plan] 模型规划失败，回退确定性映射：{'；'.join(last_errors)}", file=sys.stderr)
    return plan_from_spec(spec, plan_id=plan_id, max_parallel=max_parallel)

def write_plan(spec_path: str | Path, out_dir: str | Path,
               plan_id: str | None = None, max_parallel: int = 2,
               use_llm: bool = False, with_test_tasks: bool = True, backend=None) -> Path:
    """读取 spec.json，生成 plan.json 并返回文件路径。"""
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    if use_llm:
        plan = plan_from_spec_llm(spec, plan_id=plan_id, max_parallel=max_parallel,
                                  with_test_tasks=with_test_tasks, backend=backend)
    else:
        plan = plan_from_spec(spec, plan_id=plan_id, max_parallel=max_parallel,
                              with_test_tasks=with_test_tasks)
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    path = target / "plan.json"
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="plan_adapter.py", description="spec.json -> plan.json")
    parser.add_argument("spec", help="设计规格 spec.json 路径")
    parser.add_argument("--out", default="output/plan", help="输出目录，默认 output/plan")
    parser.add_argument("--plan-id", default=None, help="自定义计划号，默认 PLAN-<spec_id>")
    parser.add_argument("--max-parallel", type=int, default=2, help="最大并行数，默认 2")
    parser.add_argument("--backend", choices=("api", "cli"))
    parser.add_argument("--llm", action="store_true", help="调用模型拆出更细的任务清单")
    parser.add_argument("--no-tests", action="store_true",
                        help="不生成测试任务 T{n}T 与评审任务 T{n}R（默认生成）")
    args = parser.parse_args(argv)

    path = write_plan(args.spec, args.out, args.plan_id, args.max_parallel,
                      use_llm=args.llm or backend_name(args.backend) == "cli",
                      with_test_tasks=not args.no_tests, backend=args.backend)
    plan = json.loads(path.read_text(encoding="utf-8"))
    layers = {}
    for task in plan["tasks"]:
        if not task["depends_on"]:
            layers[task["task_id"]] = 1
    changed = True
    while changed:
        changed = False
        for task in plan["tasks"]:
            if task["task_id"] in layers:
                continue
            if all(dep in layers for dep in task["depends_on"]):
                layers[task["task_id"]] = max(layers[dep] for dep in task["depends_on"]) + 1
                changed = True
    print(f"计划已生成：{path}")
    print(f"计划号 {plan['plan_id']}，规格 {plan['spec_ref']['spec_id']} "
          f"v{plan['spec_ref']['version']}，任务 {len(plan['tasks'])} 个，"
          f"分层 {max(layers.values()) if layers else 0} 层")
    for task in plan["tasks"]:
        deps = ",".join(task["depends_on"]) or "-"
        print(f"  L{layers.get(task['task_id'], '?')} {task['task_id']} "
              f"{task['name']} 依赖={deps}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


def plan_feature_upgrade(spec, *, feature_id, module_ids, plan_id=None, max_parallel=2,
                         created_at=None, historical_retained=()):
    """Collapse the authorized module set before constructing the execution DAG."""
    import scaffold_contract
    scaffold = scaffold_contract.build_scaffold_contract(spec)
    plan = plan_from_spec(spec, plan_id=plan_id, max_parallel=max_parallel,
                          created_at=created_at, with_test_tasks=False)
    selected = set(module_ids)
    raw = {m['id']: m for m in spec['modules']}
    if not selected or not selected <= raw.keys():
        raise ValueError('INVALID_FEATURE_SCOPE')
    compiled = {m['module_id'].removeprefix('MOD-'): m for m in scaffold['modules']}
    groups = [sorted(selected)] + [[k] for k in sorted(raw.keys() - selected)]
    owners = {key: f'T{i}' for i, group in enumerate(groups, 1) for key in group}
    tasks = []
    for i, group in enumerate(groups, 1):
        tid = f'T{i}'
        original = [t for t in plan['tasks'] if set(t['design_refs']) & set(group)]
        task = dict(original[0])
        days = sum(float(raw[key].get('estimate_days', 1)) for key in group)
        if not 0 < days <= (10 if i == 1 else 3):
            raise ValueError('TASK_ESTIMATE_EXCEEDED')
        dependencies = {ref for key in group for ref in raw[key].get('depends_on', [])}
        dependencies.update(ref.removeprefix('MOD-') for key in group
                            for ref in compiled[key]['allowed_imports'])
        paths = sorted({p for key in group for p in compiled[key].get('owned_paths')
                        or [compiled[key]['file_path']]})
        task.update(task_id=tid, name=' + '.join(raw[k]['name'] for k in group),
                    estimate_days=days, design_refs=group, owned_paths=paths, write_paths=paths,
                    depends_on=sorted({owners[d] for d in dependencies} - {tid}),
                    requirement_refs=sorted({r for k in group for r in raw[k]['requirement_ids']}),
                    acceptance_items=list(dict.fromkeys(a for t in original for a in t['acceptance_items'])))
        if len(group) == 1:
            task.update({k: compiled[group[0]][k] for k in ('scope_kind', 'package_root',
                        'test_paths', 'max_files', 'allowed_extensions') if k in compiled[group[0]]})
        if i == 1:
            task['feature_id'] = feature_id
        tasks.append(task)
    if _has_cycle(tasks):
        raise ValueError('FEATURE_CYCLE')
    plan.update(execution_strategy='feature', feature_id=feature_id,
                tasks=_attach_test_review(tasks, _module_commands(spec)))
    for task in plan['tasks']:
        task['historical_retained'] = task['task_id'] in historical_retained
    return plan
