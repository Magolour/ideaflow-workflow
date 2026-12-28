"""需求基线闭环：围绕同一份需求稿审查、修订、复核，通过门禁后自动发布。

讨论阶段不再要求人工逐题答复。所有取舍由协调者按统一策略处理，但硬约束
不能被改写；任何接受或反驳的异议都必须经过独立复核与内容绑定。
"""

from __future__ import annotations

import json
import os
import re
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from .constraints import assess_constraint, forbidden_subjects, introduces_subject, shares_topic
from .acceptance import acceptance_semantics, is_valid_acceptance
from .contracts import ContractError
from .storage import content_hash, now_iso

REQUIRED_REVIEW_ROLES = ("ba", "user", "tech", "innovation", "risk", "skeptic")

# 局部修订按实际修改字段映射到相关角色；未列出字段一律扩大为全角色审查。
REVIEW_SCOPE_FIELD_ROLES: dict[str, tuple[str, ...]] = {
    "name": ("ba", "user"),
    "text": ("ba", "user", "skeptic"),
    "user_goal": ("ba", "user"),
    "priority": ("ba",),
    "actors": ("ba", "user"),
    "preconditions": ("ba", "tech", "risk"),
    "external_dependencies": ("tech", "risk"),
    "trigger": ("ba", "user", "tech"),
    "normal_flow": ("ba", "user", "tech", "skeptic"),
    "exceptions": ("ba", "user", "risk", "skeptic"),
    "rules": ("ba", "tech", "risk", "skeptic"),
    "acceptance": ("ba", "user", "skeptic"),
    "decisions": ("ba", "skeptic"),
    "assumptions": ("ba", "skeptic"),
}
REVIEW_PROTOCOL_VERSION = "critique-v2"
MAX_REVIEW_TASK_PASSES = 1
POLICIES = (
    "hard_constraint", "default", "scope", "tradeoff", "assumption",
    "out_of_scope", "blocked",
)
REQUIREMENT_FIELDS = (
    "name", "text", "user_goal", "priority", "actors", "preconditions",
    "external_dependencies", "trigger", "normal_flow", "exceptions", "rules",
    "acceptance", "sources", "decisions", "assumptions",
)
PRODUCT_FIELDS = ("goal", "target_users", "scenarios", "platform", "non_goals",
                  "launch_conditions", "delivery_contract")
LIST_FIELDS = {
    "actors", "preconditions", "external_dependencies", "normal_flow", "exceptions",
    "rules", "acceptance", "sources", "decisions", "assumptions",
}
DECISION_TABLE_KEYS = ("input_form", "scope", "error_handling", "output_rules", "pending_facts")
PRIORITIES = ("must", "should", "could")
SEVERITIES = ("blocking", "major", "minor")
ACTIONS = ("accept", "refute", "defer", "block")
ISSUE_CATEGORIES = ("requirement_defect", "fact_to_verify",
                    "implementation_risk", "optional_enhancement")
MAX_NEW_ISSUES_PER_REVIEW = 3
MAX_ISSUE_BACKLOG = 30

GENERIC_ACCEPTANCE = re.compile(
    r"打开「?.+?」?的操作入口|出现一个可交互的操作入口|未显示未处理异常|"
    r"按条件判断产品是否正确|功能正常即可|待补充|待确认|TODO|TBD", re.I)
OBSERVABLE_HINT = re.compile(
    r"输入|操作|点击|执行|运行|输出|返回|显示|提示|报错|错误|成功|失败|结果|等于|"
    r"增加|减少|生成|写入|读取|拒绝|接受|状态|分数|长度|数量|退出码|包含|一致|"
    r"进入|更新|记录|通知|提示|响应|→|->|预期|应")

POLICY_TEXT = (
    "协调者按统一政策自动决策：用户明确要求与禁止项是不可覆盖的硬约束；普通产品细节"
    "选择合理默认值并记录依据；功能优先级与方案取舍优先满足核心流程，再比较复杂度、"
    "风险与可验证性；缺少真实用户数据时标为假设继续；可选增强移出本版；必要外部条件"
    "无法取得或硬约束无法同时满足时必须停止并给出阻塞原因。"
)


_STALE_REF = re.compile(r"(?<![A-Za-z0-9-])R-(\d{3,})(?![A-Za-z0-9-])")


def _normalize_ref_token(match: re.Match[str]) -> str:
    return f"R-{int(match.group(1)):02d}"


def _normalize_requirement_refs(value: Any) -> Any:
    """把明确的编号别名（R-001 → R-01）统一；不碰 AC-R001-01 这类验收编号。"""
    if isinstance(value, str):
        return _STALE_REF.sub(_normalize_ref_token, value)
    if isinstance(value, list):
        return [_normalize_requirement_refs(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_requirement_refs(item) for key, item in value.items()}
    return value


def _text(value: Any, path: str, *, required: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, (str, int, float)):
        raise ContractError("INVALID_FIELD", "必须是文本", path,
                            expected="string", actual_type=type(value).__name__, value=value)
    text = str(value).strip()
    if required and not text:
        raise ContractError("INVALID_FIELD", "不能为空", path,
                            expected="non-empty string", actual_type=type(value).__name__, value=value)
    return text


def _text_list(value: Any, path: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ContractError("INVALID_FIELD", "必须是数组或文本", path,
                            expected="array or string", actual_type=type(value).__name__, value=value)
    result: list[str] = []
    for index, item in enumerate(value):
        if isinstance(item, dict):
            text = _text(item.get("text") or item.get("value") or item.get("content") or "",
                         f"{path}[{index}]")
        else:
            text = _text(item, f"{path}[{index}]")
        if text and text not in result:
            result.append(text)
    return result


def _severity(value: Any, blocking: Any = None) -> str:
    if value in SEVERITIES:
        return str(value)
    if blocking is True:
        return "blocking"
    if blocking is False:
        return "minor"
    return "major"


def _short(text: str, limit: int = 18) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip(" 。；;，,")
    return clean if len(clean) <= limit else clean[:limit]


def _canonical_issue_path(requirement_id: str, field_name: str) -> str:
    """只从结构化字段编号推导目标路径；缺少结构信息时返回空字符串，不猜关键词。"""
    req = str(requirement_id or "").strip()
    field = str(field_name or "").strip()
    if req == "product":
        return f"product.{field}" if field in PRODUCT_FIELDS else ""
    if req.startswith("R-") and field in REQUIREMENT_FIELDS:
        return f"{req}.{field}"
    return ""


def default_acceptance(text: str) -> str:
    """没有显式验收时生成可执行的最小判定条件，不使用无业务含义的兜底。"""
    clean = _text(text, "text")
    return (f"输入：按「{clean}」执行一次正常操作 → 预期：得到与「{_short(clean, 24)}」"
            "一致的可见结果；输入缺失或非法时给出明确错误提示且不改变已有结果")


def strip_forbidden_subject(text: str, subject: str) -> str:
    """从需求文本中移除与硬约束冲突的分句，而不是让模型改写硬约束。"""
    if not subject:
        return str(text or "")
    parts = re.split(r"[，,。；;]|并且|并|而且|且|和", str(text or ""))
    kept = [
        part.strip() for part in parts
        if part.strip() and subject not in part
        and not shares_topic(subject, part.strip())
        and not shares_topic(part.strip(), subject)
    ]
    return "，".join(kept)


def _scenario_record(row: Any, index: int) -> dict[str, Any]:
    if isinstance(row, str):
        text = row.strip()
        qualifiers: list[str] = []
        match = re.match(r"^(.*?)[（(]([^（）()]*)[）)]\s*$", text)
        if match and match.group(1).strip():
            action, qualifiers = match.group(1).strip(), [match.group(2).strip()]
        else:
            action = text
        return {
            "id": "", "actor": "", "trigger": "",
            "action": action, "outcome": "",
            "qualifiers": [q for q in qualifiers if q],
            "source_refs": ["legacy_text"], "text": text,
            "aliases": [], "review_required": False, "review_reasons": [],
        }
    if not isinstance(row, dict):
        raise ContractError("INVALID_FIELD", "使用场景必须是对象或文本", f"product.scenarios[{index}]")
    actor = _text(row.get("actor"), f"product.scenarios[{index}].actor", required=False)
    trigger = _text(row.get("trigger"), f"product.scenarios[{index}].trigger", required=False)
    action = _text(row.get("action") or row.get("text") or row.get("name"),
                   f"product.scenarios[{index}].action")
    outcome = _text(row.get("outcome"), f"product.scenarios[{index}].outcome", required=False)
    qualifiers = _text_list(row.get("qualifiers"), f"product.scenarios[{index}].qualifiers")
    refs = _text_list(row.get("source_refs"), f"product.scenarios[{index}].source_refs")
    aliases = _text_list(row.get("aliases"), f"product.scenarios[{index}].aliases")
    review_reasons = _text_list(row.get("review_reasons"),
                                f"product.scenarios[{index}].review_reasons")
    legacy_reason = _text(row.get("review_reason"), f"product.scenarios[{index}].review_reason",
                          required=False)
    if legacy_reason and legacy_reason not in review_reasons:
        review_reasons.append(legacy_reason)
    return {
        "id": str(row.get("id") or "").strip(),
        "actor": actor, "trigger": trigger, "action": action, "outcome": outcome,
        "qualifiers": qualifiers, "source_refs": refs,
        "text": _text(row.get("text"), f"product.scenarios[{index}].text", required=False) or action,
        "aliases": aliases, "review_required": bool(row.get("review_required")) or bool(review_reasons),
        "review_reasons": review_reasons,
    }


def _render_scenario(record: dict[str, Any]) -> str:
    text = record["action"]
    if record["actor"] or record["trigger"] or record["outcome"]:
        parts = []
        if record["actor"]:
            parts.append(f"参与者：{record['actor']}")
        if record["trigger"]:
            parts.append(f"触发：{record['trigger']}")
        parts.append(f"动作：{record['action']}")
        if record["outcome"]:
            parts.append(f"结果：{record['outcome']}")
        text = "；".join(parts)
    if record["qualifiers"]:
        text = f"{text}（{'；'.join(record['qualifiers'])}）"
    return text


def _qualifiers_compatible(left: list[str], right: list[str]) -> bool:
    """Only treat qualifiers as equivalent when identical or absent on one side."""
    if not left or not right:
        return True
    normalize = lambda value: re.sub(r"\s+", "", str(value)).lower()  # noqa: E731
    return {normalize(item) for item in left} == {normalize(item) for item in right}


def _normalize_scenarios(raw: Any, idea: str) -> tuple[list[str], list[dict[str, Any]]]:
    rows = raw if isinstance(raw, list) else ([] if raw is None else [raw])
    records: list[dict[str, Any]] = []
    by_core: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    explicit_ids = {
        str(row.get("id")).strip() for row in rows
        if isinstance(row, dict) and str(row.get("id") or "").strip()
    }
    used_ids: set[str] = set()
    auto_counter = 0

    def next_auto_id() -> str:
        nonlocal auto_counter
        while True:
            auto_counter += 1
            candidate = f"SCN-{auto_counter:02d}"
            if candidate not in explicit_ids and candidate not in used_ids:
                return candidate

    for index, row in enumerate(rows, 1):
        if isinstance(row, str) and not row.strip():
            continue
        record = _scenario_record(row, index)
        explicit = isinstance(row, dict) and str(row.get("id") or "").strip()
        if explicit:
            record_id = str(row["id"]).strip()
            if record_id in used_ids:
                record["aliases"].append(record_id)
                record_id = next_auto_id()
                record["review_reasons"].append(f"输入中存在重复场景编号 {record['aliases'][-1]}")
            record["id"] = record_id
        else:
            record["id"] = next_auto_id()
        used_ids.add(record["id"])
        record["aliases"] = [str(a) for a in record["aliases"]
                             if str(a) and str(a) != record["id"]]
        if record.get("review_required") and not record["review_reasons"]:
            record["review_reasons"].append("上游标记需定向审查")
        core = (record["actor"], record["trigger"], record["action"], record["outcome"])
        merged = False
        for existing in by_core.get(core, []):
            if not _qualifiers_compatible(existing["qualifiers"], record["qualifiers"]):
                continue
            for qualifier in record["qualifiers"]:
                if qualifier and qualifier not in existing["qualifiers"]:
                    existing["qualifiers"].append(qualifier)
            for ref in record["source_refs"]:
                if ref and ref not in existing["source_refs"]:
                    existing["source_refs"].append(ref)
            for alias in [record["id"], *record["aliases"]]:
                if alias and alias != existing["id"] and alias not in existing["aliases"]:
                    existing["aliases"].append(alias)
            for reason in record["review_reasons"]:
                if reason not in existing["review_reasons"]:
                    existing["review_reasons"].append(reason)
            existing["review_required"] = bool(existing["review_reasons"])
            merged = True
            break
        if merged:
            continue
        for other in by_core.get(core, []):
            if _qualifiers_compatible(other["qualifiers"], record["qualifiers"]):
                continue
            reason = (f"与场景 {other['id']} 主体/触发/动作/结果相同但限定条件不同，"
                      "不能直接合并，需定向确认适用范围")
            if reason not in record["review_reasons"]:
                record["review_reasons"].append(reason)
            reverse = (f"与场景 {record['id']} 主体/触发/动作/结果相同但限定条件不同，"
                       "不能直接合并，需定向确认适用范围")
            if reverse not in other["review_reasons"]:
                other["review_reasons"].append(reverse)
            other["review_required"] = True
        record["review_required"] = bool(record["review_reasons"])
        by_core.setdefault(core, []).append(record)
        records.append(record)
    if not records:
        text = _short(idea, 40) or "按原始需求描述的主要场景"
        fallback = _scenario_record(text, 1)
        fallback["id"] = next_auto_id()
        fallback["review_required"] = bool(fallback["review_reasons"])
        records = [fallback]
    rendered = [_render_scenario(record) for record in records]
    return rendered, records


def _normalize_product(raw: Any, idea: str, *, user_text: str | None = None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    goal = _text(raw.get("goal") or idea, "product.goal")
    target_users = _text_list(raw.get("target_users"), "product.target_users")
    if not target_users:
        target_users = ["普通用户"]
    record_rows = raw.get("scenario_records")
    if isinstance(record_rows, list) and record_rows:
        existing_rendered = {
            _render_scenario(_scenario_record(row, index))
            for index, row in enumerate(record_rows, 1)
            if isinstance(row, dict)
        }
        extras: list[Any] = []
        raw_scenarios = raw.get("scenarios")
        if isinstance(raw_scenarios, list):
            for item in raw_scenarios:
                if (isinstance(item, str) and item.strip()
                        and item.strip() not in existing_rendered):
                    extras.append(item)
        raw_scenario_rows: Any = list(record_rows) + extras
    else:
        raw_scenario_rows = raw.get("scenarios")
        if not raw_scenario_rows and raw.get("scenario_records"):
            raw_scenario_rows = raw.get("scenario_records")
    scenarios, scenario_records = _normalize_scenarios(raw_scenario_rows, idea)
    scenario_id_map: dict[str, str] = {}
    for record in scenario_records:
        for alias in record.get("aliases") or []:
            scenario_id_map[str(alias)] = record["id"]
    scenario_review_items = [
        {"id": record["id"], "reasons": list(record["review_reasons"])}
        for record in scenario_records if record.get("review_required")
    ]
    platform = _text_list(raw.get("platform"), "product.platform")
    non_goals: list[dict[str, str]] = []
    for index, row in enumerate(raw.get("non_goals") or []):
        if isinstance(row, str):
            item, reason, condition = row, "明确移出本版范围", ""
        elif isinstance(row, dict):
            item = _text(row.get("item") or row.get("text"), f"product.non_goals[{index}].item")
            reason = _text(row.get("reason"), f"product.non_goals[{index}].reason", required=False) or "明确移出本版范围"
            condition = _text(row.get("condition"), f"product.non_goals[{index}].condition", required=False)
        else:
            continue
        if item:
            goal_row = {"item": item, "reason": reason}
            if condition:
                goal_row["condition"] = condition
            non_goals.append(goal_row)
    launch_conditions = _text_list(raw.get("launch_conditions"), "product.launch_conditions")
    result = {
        "goal": goal, "target_users": target_users, "scenarios": scenarios,
        "scenario_records": scenario_records,
        "scenario_id_map": scenario_id_map,
        "scenario_review_items": scenario_review_items,
        "platform": platform, "non_goals": non_goals,
        "launch_conditions": launch_conditions,
    }
    if raw.get("delivery_contract") is not None:
        result["delivery_contract"] = normalize_delivery_contract(
            raw.get("delivery_contract"), idea=idea, platform=platform,
            user_text=user_text)
    for preserved_key in ("engineering_tasks", "fact_checks"):
        if isinstance(raw.get(preserved_key), list):
            result[preserved_key] = deepcopy(raw[preserved_key])
    return _normalize_requirement_refs(result)


DELIVERY_SOURCES = ("user_requirement", "reviewed_default", "legacy_standard")
DELIVERY_FIELD_SOURCES = ("user_requirement", "reviewed_default")
DELIVERY_APP_ALIASES = {
    "cli": "cli", "command_line": "cli", "命令行": "cli",
    "web": "web", "service_web": "web", "web_service": "web",
    "static_web": "web", "static": "web", "web_static": "web",
}
DELIVERY_MODE_ALIASES = {
    "single_file": "single_file", "single-file": "single_file",
    "singlefile": "single_file", "static": "single_file",
    "static_web": "single_file", "web_static": "single_file",
    "multi_file": "multi_file", "multi-file": "multi_file",
    "service": "service", "http": "service", "server": "service",
}
LAUNCH_MODES = ("command", "file", "http")
DELIVERY_FIELD_GUIDE: dict[str, str] = {
    "app_type": "产品类型，只能是 cli 或 web",
    "interaction": "交互形态，只能是 cli 或 web",
    "delivery": "交付方式：multi_file/single_file/service",
    "launch": "用户访问方式，只能是 command/file/http：CLI=command；直接打开静态文件=file；浏览器访问本地服务=http（即使服务由命令启动也属于 http）；browser 不是合法枚举",
    "start": "如何启动服务或打开产品的说明；服务型 Web 可由命令启动，但 launch 仍是 http",
    "entry": "工程入口文件路径，例如 index.html 或 main.py",
    "allows_backend": "是否允许后端服务（true/false）",
    "offline": "是否支持离线运行（true/false）",
    "allows_network": "是否允许网络请求（true/false）",
    "allows_external_dependencies": "是否允许外部依赖（true/false）",
    "required_artifacts": "必需产物路径的字符串数组",
}


def delivery_field_reference() -> dict[str, Any]:
    """字段修复、错误详情和提示共用的交付契约合法值/组合约束。"""
    return {
        "allowed_values": {
            "app_type": ["cli", "web"],
            "interaction": ["cli", "web"],
            "delivery": sorted(set(DELIVERY_MODE_ALIASES.values())),
            "launch": list(LAUNCH_MODES),
            "allows_backend": [True, False],
            "offline": [True, False],
            "allows_network": [True, False],
            "allows_external_dependencies": [True, False],
        },
        "field_guide": dict(DELIVERY_FIELD_GUIDE),
        "combinations": [
            "app_type=cli 时 launch 必须为 command",
            "app_type=web 时 launch 只能是 file（静态页面）或 http（浏览器访问本地服务），不能是 command",
            "launch=file 时 allows_backend 必须为 false，且不能依赖网络服务",
            "launch=http 表示用户通过浏览器访问本地服务；start 描述如何启动服务，不等于 launch=command",
            "browser 不是合法枚举值，不要猜测替换用户交付要求",
        ],
    }


_BINARY_ARTIFACT_RE = re.compile(r"\.(?:exe|dll|msi|dmg|apk)(?:\b|[）)\s]|$)", re.IGNORECASE)


def _has_binary_artifact(text: str) -> bool:
    return bool(_BINARY_ARTIFACT_RE.search(str(text or "")))


def _rel_entry(value: Any, path: str) -> str:
    text = _text(value, path, required=False)
    if not text:
        return ""
    if (text.startswith(("/", "\\"))
            or re.match(r"^[A-Za-z]:", text)
            or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text)
            or ".." in text.replace("\\", "/").split("/")):
        raise ContractError("INVALID_FIELD", "入口必须是工程内相对路径", path)
    return text.replace("\\", "/")


def _unsupported_delivery_contract(declared: str, raw: dict[str, Any]) -> dict[str, Any]:
    source = str(raw.get("source") or "user_requirement").strip()
    if source not in DELIVERY_FIELD_SOURCES:
        source = "user_requirement"
    reason = f"显式声明的项目类型 {declared!r} 暂不支持；不会改写为 CLI"
    return {
        "app_type": declared,
        "capability": "unsupported",
        "supported": False,
        "unsupported_reason": reason,
        "interaction": declared,
        "delivery": "",
        "entry": "",
        "start": "",
        "launch": "",
        "offline": False,
        "allows_backend": False,
        "allows_network": False,
        "allows_external_dependencies": False,
        "required_artifacts": [],
        "user_io": {},
        "error_semantics": "",
        "references": {},
        "source": source,
        "decisions": [{
            "field": "app_type", "value": declared, "source": source,
            "reason": f"用户显式声明 {declared}",
        }],
        "reviewed": False,
        "review_status": "not_applicable",
        "review": {},
    }


DELIVERY_REQUIRED_FIELDS = (
    "app_type", "interaction", "delivery", "launch", "entry",
    "allows_backend", "offline", "allows_network",
    "allows_external_dependencies", "required_artifacts",
)
DELIVERY_OPTIONAL_FIELDS = ("start",)
DELIVERY_ALLOWED_DECISION_FIELDS = DELIVERY_REQUIRED_FIELDS + DELIVERY_OPTIONAL_FIELDS
_DELIVERY_FIELD_EVIDENCE = {
    "app_type": {
        "web": ("web", "网页", "浏览器", "页面", "html", "前端", "file://"),
        "cli": ("命令行", "终端", "cli", "命令"),
    },
    "delivery": {
        "single_file": ("单文件", "single_file", "single-file", "单个html", "单个 html",
                        "单页", "一个html", "一个 html", "file://"),
        "service": ("后台服务", "本机服务", "http 服务", "http服务", "http server",
                    "http.server", "uvicorn", "flask", "后端", "api 接口", "api接口"),
        "multi_file": ("多文件", "多个文件"),
    },
    "launch": {
        "file": ("file://", "双击", "直接打开", "本地打开"),
        "http": ("http", "本机服务", "启动服务", "服务启动"),
        "command": ("命令行", "终端", "cli", "命令"),
    },
    "allows_backend": {
        True: ("后端", "服务端", "api", "本机服务", "http 服务", "http服务"),
        False: ("无后端", "不需要后端", "无需后端", "不依赖后端", "无服务端",
                "无服务器", "没有后端", "纯静态", "不接后端"),
    },
    "offline": {
        True: ("离线", "无外网", "不联网", "无网络", "断网"),
        False: ("联网", "在线", "网络请求"),
    },
    "allows_network": {
        False: ("无网络", "无外网", "不联网", "离线", "不访问网络", "无网络请求"),
        True: ("联网", "网络请求", "访问网络", "在线服务"),
    },
    "allows_external_dependencies": {
        True: ("第三方", "外部服务", "外部接口", "依赖库", "数据库", "支付", "短信", "地图"),
        False: ("无第三方", "不使用第三方", "仅标准库", "零依赖", "不依赖外部", "无外部依赖"),
    },
}


def _delivery_value_grounded(field: str, value: Any, user_text: str) -> bool:
    """只核验模型声明的 user_requirement 是否能在原始输入中找到依据。

    不用于推断字段值；未命中时来源降级为 reviewed_default，等待审查角色复核。
    """
    text = str(user_text or "").lower()
    if not text:
        return False
    if field == "entry":
        return bool(str(value or "").lower() and str(value).lower() in text)
    if field == "start":
        needle = " ".join(str(value or "").strip().lower().split())
        haystack = " ".join(text.split())
        return bool(needle and needle in haystack)
    if field == "required_artifacts":
        return bool(value) and all(str(item).lower() in text for item in value)
    evidence_field = "app_type" if field == "interaction" else field
    mapping = _DELIVERY_FIELD_EVIDENCE.get(evidence_field) or {}
    tokens = mapping.get(value)
    if not tokens:
        return False
    return any(str(token).lower() in text for token in tokens)


def normalize_delivery_contract(raw: Any, *, idea: str = "",
                                platform: list[str] | None = None,
                                user_text: str | None = None) -> dict[str, Any]:
    """Pre-freeze explicit delivery contract normalizer.

    只做字段类型检查、合法别名转换、来源核验与一致性校验；
    不从 idea/platform 关键词推断任何交付字段，也不静默改写显式值。
    """
    if raw is not None and not isinstance(raw, dict):
        raise ContractError("INVALID_FIELD", "delivery_contract 必须是对象",
                            "product.delivery_contract")
    raw = dict(raw or {})
    path = "product.delivery_contract"
    declared_raw = str(raw.get("app_type") or "").strip()
    declared_lower = declared_raw.lower()
    if declared_raw and declared_lower not in DELIVERY_APP_ALIASES:
        source = str(raw.get("source") or "").strip()
        if source not in DELIVERY_FIELD_SOURCES:
            source = "reviewed_default"
        return _unsupported_delivery_contract(declared_raw, {**raw, "source": source})
    missing = [field for field in DELIVERY_REQUIRED_FIELDS
               if field not in raw or raw.get(field) is None]
    if missing:
        raise ContractError(
            "MISSING_DELIVERY_FIELD",
            "交付契约缺少明确字段：" + "、".join(missing)
            + "；请返回需求协调者补全并说明来源或默认理由，不能由程序猜测",
            f"{path}.{missing[0]}")

    original_text = (str(user_text) if user_text is not None
                     else " ".join([str(idea or ""), *(platform or [])]))
    raw_top_source = str(raw.get("source") or "").strip()
    if "declared_source" in raw:
        declared_source = str(raw.get("declared_source") or "").strip()
    else:
        declared_source = raw_top_source if raw_top_source not in DELIVERY_FIELD_SOURCES else ""

    def field_value(field: str, value: Any) -> Any:
        if field == "app_type":
            key = str(value).strip().lower()
            if key not in DELIVERY_APP_ALIASES:
                raise ContractError("INVALID_ENUM",
                                    f"不支持的 app_type：{value!r}", f"{path}.app_type")
            return DELIVERY_APP_ALIASES[key]
        if field == "interaction":
            key = str(value).strip().lower()
            if key not in DELIVERY_APP_ALIASES:
                raise ContractError("INVALID_ENUM",
                                    f"不支持的 interaction：{value!r}", f"{path}.interaction")
            return DELIVERY_APP_ALIASES[key]
        if field == "delivery":
            if not isinstance(value, str) or not value.strip():
                raise ContractError("INVALID_FIELD", "delivery 必须是非空字符串",
                                    f"{path}.delivery")
            key = value.strip().lower()
            if key not in DELIVERY_MODE_ALIASES:
                raise ContractError("INVALID_ENUM",
                                    f"不支持的交付方式：{value!r}（允许 {sorted(set(DELIVERY_MODE_ALIASES.values()))}）",
                                    f"{path}.delivery")
            return DELIVERY_MODE_ALIASES[key]
        if field == "launch":
            if not isinstance(value, str) or value.strip().lower() not in LAUNCH_MODES:
                raise ContractError("INVALID_ENUM",
                                    f"不支持的启动方式：{value!r}（允许 {list(LAUNCH_MODES)}；launch 是用户访问方式：CLI=command，静态页面=file，浏览器访问本地服务=http，browser 不是合法值）",
                                    f"{path}.launch", expected=list(LAUNCH_MODES),
                                    actual_type=type(value).__name__, value=value)
            return value.strip().lower()
        if field == "entry":
            return _rel_entry(value, f"{path}.entry")
        if field in {"allows_backend", "offline", "allows_network",
                     "allows_external_dependencies"}:
            if not isinstance(value, bool):
                raise ContractError(
                    "INVALID_FIELD",
                    f"{field} 必须是布尔值（true/false），不能是 {type(value).__name__}",
                    f"{path}.{field}")
            return value
        if field == "required_artifacts":
            if not isinstance(value, list) or not all(
                    isinstance(item, str) and item.strip() for item in value):
                raise ContractError("INVALID_FIELD", "required_artifacts 必须是字符串数组",
                                    f"{path}.required_artifacts")
            return [_rel_entry(item, f"{path}.required_artifacts[{index}]")
                    for index, item in enumerate(value)]
        return value

    values: dict[str, Any] = {}
    supplied: dict[str, dict[str, Any]] = {}
    decisions_raw = raw.get("decisions")
    if decisions_raw is not None:
        if not isinstance(decisions_raw, list):
            raise ContractError("INVALID_FIELD", "delivery_contract.decisions 必须是数组",
                                f"{path}.decisions")
        for index, row in enumerate(decisions_raw):
            if not isinstance(row, dict):
                raise ContractError("INVALID_FIELD", "交付决定项必须是对象",
                                    f"{path}.decisions[{index}]")
            field = str(row.get("field") or "").strip()
            source = str(row.get("source") or "").strip()
            reason = str(row.get("reason") or "").strip()
            if field not in DELIVERY_ALLOWED_DECISION_FIELDS:
                raise ContractError("INVALID_ENUM",
                                    f"不支持的交付决定字段：{field!r}",
                                    f"{path}.decisions[{index}].field",
                                    expected=list(DELIVERY_ALLOWED_DECISION_FIELDS),
                                    actual_type=type(row.get("field")).__name__,
                                    value=field)
            if source not in DELIVERY_FIELD_SOURCES:
                raise ContractError("INVALID_ENUM",
                                    f"交付决定 source 必须是 {'/'.join(DELIVERY_FIELD_SOURCES)}，实际 {source!r}；"
                                    "来源身份由程序与审查记录维护",
                                    f"{path}.decisions[{index}].source",
                                    expected=list(DELIVERY_FIELD_SOURCES),
                                    actual_type=type(row.get("source")).__name__, value=source)
            if source == "reviewed_default" and not reason:
                raise ContractError("INVALID_FIELD", "默认交付决定必须写明默认理由",
                                    f"{path}.decisions[{index}].reason")
            supplied[field] = {"field": field, "value": row.get("value"),
                               "source": source, "reason": reason}

    for field in DELIVERY_REQUIRED_FIELDS:
        values[field] = field_value(field, raw.get(field))

    app_type = values["app_type"]
    interaction = values["interaction"]
    delivery = values["delivery"]
    launch = values["launch"]
    entry = values["entry"]
    allows_backend = values["allows_backend"]
    offline = values["offline"]
    allows_network = values["allows_network"]
    allows_external = values["allows_external_dependencies"]
    required_artifacts = values["required_artifacts"]
    start_value = _text(
        raw.get("start") or raw.get("start_command") or raw.get("launch_command"),
        f"{path}.start", required=False) or (
        f"浏览器打开 {entry}（file://）" if launch == "file" else "")

    def conflict(message: str, field: str) -> None:
        raise ContractError("DELIVERY_CONFLICT",
                            f"交付契约字段冲突：{message}",
                            f"{path}.{field}")

    if interaction != app_type:
        conflict(f"app_type={app_type!r} 与 interaction={interaction!r} 不一致",
                 "interaction")
    if app_type == "cli" and delivery == "service":
        conflict("命令行交付不能声明 delivery=service", "delivery")
    if app_type == "cli" and launch != "command":
        conflict(f"命令行交付必须显式 launch=command，实际 {launch!r}", "launch")
    if app_type == "web" and launch == "command":
        conflict("网页交付不能使用 launch=command", "launch")
    if delivery == "single_file" and allows_backend:
        conflict("delivery=single_file 与 allows_backend=true 互斥", "allows_backend")
    if delivery == "service" and not allows_backend:
        conflict("delivery=service 与 allows_backend=false 互斥", "allows_backend")
    if launch == "file" and allows_backend:
        conflict("launch=file 与 allows_backend=true 互斥", "allows_backend")
    if offline and allows_network:
        conflict("offline=true 与 allows_network=true 互斥", "allows_network")
    if delivery == "single_file" and len(required_artifacts) > 1:
        conflict("delivery=single_file 不能声明多个 required_artifacts",
                 "required_artifacts")
    if _has_binary_artifact(entry):
        conflict("交付入口不支持预编译二进制可执行组件（.exe/.dll/.msi 等），请改为源码入口", "entry")
    if any(_has_binary_artifact(item) for item in required_artifacts):
        conflict("required_artifacts 不支持预编译二进制可执行组件（.exe/.dll/.msi 等），请改为源码/静态资源产物",
                 "required_artifacts")

    decisions: list[dict[str, Any]] = []
    for field in DELIVERY_REQUIRED_FIELDS:
        value = values[field]
        row = supplied.get(field)
        if row is not None:
            source = row["source"]
            reason = row["reason"]
            if source == "user_requirement" and not _delivery_value_grounded(
                    field, value, original_text):
                source = "reviewed_default"
                reason = ((reason + "；") if reason else "") + (
                    "模型声明该字段来自用户要求，但原始输入没有明确依据，降级为待审查默认决定")
            if source == "reviewed_default" and not reason:
                reason = "协调者选择默认值，需当前版本审查确认"
        else:
            source = "reviewed_default"
            reason = "协调者未提供逐项来源，按默认值处理并等待当前版本审查确认"
        decisions.append({"field": field, "value": value,
                          "source": source, "reason": reason})
    if "start" in supplied:
        row = supplied["start"]
        source = row["source"]
        reason = row["reason"]
        if source == "user_requirement" and not _delivery_value_grounded(
                "start", start_value, original_text):
            source = "reviewed_default"
            reason = ((reason + "；") if reason else "") + (
                "模型声明该字段来自用户要求，但原始输入没有明确依据，降级为待审查默认决定")
        if source == "reviewed_default" and not reason:
            reason = "协调者选择默认值，需当前版本审查确认"
        decisions.append({"field": "start", "value": start_value,
                          "source": source, "reason": reason})
    default_fields = [row for row in decisions if row["source"] == "reviewed_default"]
    top_source = "reviewed_default" if default_fields else "user_requirement"
    capability = ("cli" if app_type == "cli" else
                  "static_web" if not allows_backend else "web_service")
    error_semantics = _text(raw.get("error_semantics"), f"{path}.error_semantics",
                            required=False)
    result = {
        "app_type": app_type,
        "capability": capability,
        "supported": True,
        "interaction": interaction,
        "delivery": delivery,
        "entry": entry,
        "start": start_value,
        "launch": launch,
        "offline": offline,
        "allows_backend": allows_backend,
        "allows_network": allows_network,
        "allows_external_dependencies": allows_external,
        "required_artifacts": required_artifacts,
        "user_io": raw.get("user_io") if isinstance(raw.get("user_io"), dict) else {},
        "error_semantics": error_semantics,
        "references": raw.get("references") if isinstance(raw.get("references"), dict) else {},
        "source": top_source,
        "declared_source": declared_source or raw.get("declared_source", ""),
        "decisions": decisions,
        "reviewed": False,
        "review_status": "not_required" if top_source == "user_requirement" else "pending_review",
        "review": {},
    }
    if raw.get("name"):
        result["name"] = _text(raw.get("name"), f"{path}.name", required=False)
    if isinstance(raw.get("shared_resources"), list):
        result["shared_resources"] = deepcopy(raw["shared_resources"])
    return result


def validate_frozen_delivery_contract(raw: Any, *, context: str = "") -> dict[str, Any]:
    """Post-freeze strict read: no keyword inference, no bool coercion, no enum remap."""
    label = f"{context or 'delivery_contract'}"
    if not isinstance(raw, dict) or not raw:
        raise ContractError("MISSING_DELIVERY_CONTRACT",
                            "冻结交付契约缺失；请返回需求协调者补全并完成审查", label)
    path = "delivery_contract"
    app_raw = str(raw.get("app_type") or "").strip()
    if not app_raw:
        raise ContractError("MISSING_DELIVERY_CONTRACT", "冻结交付契约缺少 app_type", path)
    app_lower = app_raw.lower()
    if app_lower not in {"cli", "web"}:
        if app_lower in DELIVERY_APP_ALIASES:
            raise ContractError("INVALID_DELIVERY_CONTRACT",
                                f"冻结交付契约必须使用规范类型 cli/web，而不是 {app_raw!r}", path)
        raise ContractError("UNSUPPORTED_DELIVERY_TYPE",
                            f"显式声明的项目类型 {app_raw!r} 暂不支持；不会改写为 CLI", path)
    app_type = app_lower
    interaction = str(raw.get("interaction") or app_type).strip().lower()
    if interaction not in {"cli", "web"}:
        raise ContractError("INVALID_DELIVERY_CONTRACT",
                            f"不支持的 interaction：{raw.get('interaction')!r}", f"{path}.interaction")
    if interaction != app_type:
        raise ContractError("DELIVERY_CONFLICT", "app_type 与 interaction 冲突",
                            f"{path}.interaction")
    delivery = str(raw.get("delivery") or "").strip().lower()
    if delivery not in {"multi_file", "single_file", "service"}:
        raise ContractError("INVALID_DELIVERY_CONTRACT",
                            f"冻结交付方式必须是 multi_file/single_file/service，实际 {raw.get('delivery')!r}",
                            f"{path}.delivery")
    bool_values: dict[str, bool] = {}
    for key in ("offline", "allows_backend", "allows_network",
                "allows_external_dependencies"):
        if key not in raw:
            raise ContractError("MISSING_DELIVERY_CONTRACT", f"冻结交付契约缺少布尔字段 {key}",
                                f"{path}.{key}")
        value = raw[key]
        if not isinstance(value, bool):
            raise ContractError("INVALID_FIELD",
                                f"冻结交付契约 {key} 必须是布尔值，不能是 {type(value).__name__}",
                                f"{path}.{key}")
        bool_values[key] = value
    entry = _rel_entry(raw.get("entry"), f"{path}.entry")
    if not entry:
        raise ContractError("MISSING_DELIVERY_CONTRACT", "冻结交付契约缺少 entry", f"{path}.entry")
    launch = str(raw.get("launch") or "").strip().lower()
    if launch and launch not in LAUNCH_MODES:
        raise ContractError("INVALID_ENUM", f"不支持的启动方式：{raw.get('launch')!r}（允许 {list(LAUNCH_MODES)}；launch 是用户访问方式，browser 不是合法值）",
                            f"{path}.launch", expected=list(LAUNCH_MODES),
                            actual_type=type(raw.get('launch')).__name__, value=raw.get('launch'))
    allowed_sources = {"user_requirement", "reviewed_default", "legacy_standard"}
    source = str(raw.get("source") or "").strip()
    if source not in allowed_sources:
        raise ContractError("INVALID_DELIVERY_CONTRACT",
                            f"冻结交付契约 source 非法：{raw.get('source')!r}", f"{path}.source")
    decisions = raw.get("decisions")
    normalized_decisions: list[dict[str, Any]] = []
    if decisions is not None:
        if not isinstance(decisions, list):
            raise ContractError("INVALID_DELIVERY_CONTRACT", "delivery_contract.decisions 必须是数组",
                                f"{path}.decisions")
        for index, row in enumerate(decisions):
            if not isinstance(row, dict):
                raise ContractError("INVALID_FIELD", "交付决定项必须是对象",
                                    f"{path}.decisions[{index}]")
            field = str(row.get("field") or "").strip()
            row_source = str(row.get("source") or "").strip()
            reason = str(row.get("reason") or "").strip()
            if (not field or field not in DELIVERY_ALLOWED_DECISION_FIELDS
                    or row_source not in DELIVERY_FIELD_SOURCES):
                raise ContractError("INVALID_DELIVERY_CONTRACT",
                                    "交付决定项必须有合法 field 与 source",
                                    f"{path}.decisions[{index}]",
                                    expected={"field": list(DELIVERY_ALLOWED_DECISION_FIELDS),
                                              "source": list(DELIVERY_FIELD_SOURCES)},
                                    actual_type=type(row).__name__,
                                    value={"field": field, "source": row_source})
            if row_source == "reviewed_default" and not reason:
                raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                    f"默认决定 {field} 缺少审查依据/理由",
                                    f"{path}.decisions[{index}]")
            normalized_decisions.append({"field": field, "value": row.get("value"),
                                         "source": row_source, "reason": reason})
    review = raw.get("review")
    if source == "reviewed_default":
        if raw.get("reviewed") is not True or not isinstance(review, dict):
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "reviewed_default 契约缺少已审查标记与审查记录",
                                f"{path}.review")
        reviewed_by = review.get("reviewed_by")
        if not isinstance(reviewed_by, list) or not reviewed_by or not all(
                isinstance(item, str) and item.strip() for item in reviewed_by):
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "reviewed_default 契约缺少当前版本审查角色",
                                f"{path}.review.reviewed_by")
        if type(review.get("baseline_version")) is not int or review["baseline_version"] < 1:
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "reviewed_default 契约缺少当前基线版本",
                                f"{path}.review.baseline_version")
        if not str(review.get("baseline_hash") or "").strip():
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "reviewed_default 契约缺少当前基线哈希",
                                f"{path}.review.baseline_hash")
        if not normalized_decisions:
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "reviewed_default 契约缺少逐项默认决定",
                                f"{path}.decisions")
        default_rows = [row for row in normalized_decisions
                        if row["source"] == "reviewed_default"]
        if not default_rows:
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "reviewed_default 契约没有默认决定来源项",
                                f"{path}.decisions")
        required_fields = {"app_type", "delivery", "entry", "offline",
                           "allows_backend", "allows_network"}
        missing_fields = required_fields - {row["field"] for row in normalized_decisions}
        if missing_fields:
            raise ContractError("UNREVIEWED_DELIVERY_CONTRACT",
                                "默认交付决定未逐项记录：" + "、".join(sorted(missing_fields)),
                                f"{path}.decisions")
    elif source == "legacy_standard":
        if raw.get("capability") not in {None, "cli", "web_service", "static_web"}:
            raise ContractError("INVALID_DELIVERY_CONTRACT", "legacy_standard 契约非法", path)
    required_artifacts = raw.get("required_artifacts")
    if required_artifacts is None:
        required_artifacts = []
    if not isinstance(required_artifacts, list) or not all(
            isinstance(item, str) and item.strip() for item in required_artifacts):
        raise ContractError("INVALID_FIELD", "required_artifacts 必须是字符串数组",
                            f"{path}.required_artifacts")
    required_artifacts = [_rel_entry(item, f"{path}.required_artifacts[{i}]")
                          for i, item in enumerate(required_artifacts)]
    if delivery == "single_file" and bool_values["allows_backend"]:
        raise ContractError("DELIVERY_CONFLICT", "单文件交付契约不允许同时要求后端服务",
                            f"{path}.allows_backend")
    if delivery == "service" and not bool_values["allows_backend"]:
        raise ContractError("DELIVERY_CONFLICT", "service 交付契约必须允许后端服务",
                            f"{path}.allows_backend")
    if delivery == "single_file" and len(required_artifacts) > 1:
        raise ContractError("DELIVERY_CONFLICT", "单文件交付契约只能声明一个必需产物",
                            f"{path}.required_artifacts")
    if bool_values["offline"] and bool_values["allows_network"]:
        raise ContractError("DELIVERY_CONFLICT", "离线交付契约不能允许网络访问",
                            f"{path}.allows_network")
    if launch == "file" and bool_values["allows_backend"]:
        raise ContractError("DELIVERY_CONFLICT", "file:// 启动契约不能同时依赖后端服务",
                            f"{path}.launch")
    if app_type == "cli" and delivery == "service":
        raise ContractError("DELIVERY_CONFLICT", "命令行交付不能使用 service 交付方式",
                            f"{path}.delivery")
    if _has_binary_artifact(entry):
        raise ContractError("DELIVERY_CONFLICT",
                            "交付入口不支持预编译二进制可执行组件（.exe/.dll/.msi 等）",
                            f"{path}.entry")
    if any(_has_binary_artifact(item) for item in required_artifacts):
        raise ContractError("DELIVERY_CONFLICT",
                            "required_artifacts 不支持预编译二进制可执行组件（.exe/.dll/.msi 等）",
                            f"{path}.required_artifacts")
    capability = ("cli" if app_type == "cli" else
                  "static_web" if not bool_values["allows_backend"] else "web_service")
    contract = {
        "app_type": app_type,
        "capability": capability,
        "supported": True,
        "interaction": interaction,
        "delivery": delivery,
        "entry": entry,
        "start": str(raw.get("start") or "").strip(),
        "launch": launch or ("command" if app_type == "cli" else
                             "file" if capability == "static_web" else "http"),
        "offline": bool_values["offline"],
        "allows_backend": bool_values["allows_backend"],
        "allows_network": bool_values["allows_network"],
        "allows_external_dependencies": bool_values["allows_external_dependencies"],
        "required_artifacts": required_artifacts,
        "user_io": raw.get("user_io") if isinstance(raw.get("user_io"), dict) else {},
        "error_semantics": str(raw.get("error_semantics") or "").strip(),
        "references": raw.get("references") if isinstance(raw.get("references"), dict) else {},
        "source": source,
        "decisions": normalized_decisions,
        "reviewed": bool(raw.get("reviewed")) if source == "reviewed_default" else False,
        "review_status": str(raw.get("review_status") or (
            "reviewed" if source == "reviewed_default" else "not_required")),
        "review": review if isinstance(review, dict) else {},
    }
    if isinstance(raw.get("declared_source"), str):
        contract["declared_source"] = raw["declared_source"]
    if isinstance(raw.get("names"), list):
        contract["names"] = list(raw["names"])
    if raw.get("name"):
        contract["name"] = str(raw.get("name"))
    if isinstance(raw.get("shared_resources"), list):
        contract["shared_resources"] = deepcopy(raw["shared_resources"])
    return contract


_RUNTIME_DEPENDENCY = re.compile(
    r"python|node\.?js|java(\s|$)|运行时|解释器|操作系统|\bos\b|windows|linux|macos|"
    r"终端|命令行|shell|powershell|\bcmd\b|浏览器|标准库|依赖库", re.I)
_EXTERNAL_SERVICE = re.compile(
    r"第三方|外部服务|接口|\bapi\b|账号|账户|密钥|\bkey\b|token|证书|资质|云|数据库|"
    r"支付|短信|微信|钉钉|\bsdk\b|许可证|域名|服务器|硬件|设备|网关", re.I)


def _separate_runtime_dependencies(dependencies: list[str], preconditions: list[str]
                                   ) -> tuple[list[str], list[str]]:
    """通用运行环境属于前置状态，不是开发外部依赖，避免误生成阻塞项。"""
    external: list[str] = []
    pre = list(preconditions)
    for dependency in dependencies:
        if _RUNTIME_DEPENDENCY.search(dependency) and not _EXTERNAL_SERVICE.search(dependency):
            if dependency not in pre:
                pre.append(dependency)
        else:
            external.append(dependency)
    return external, pre


def normalize_requirement(row: dict[str, Any], *, req_id: str | None = None,
                          index: int = 0,
                          cleanup_log: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ContractError("INVALID_FIELD", "需求条目必须是对象", f"requirements[{index}]")
    base = f"requirements[{index}]"
    raw_decisions = row.get("decisions")
    cleaned_decisions = raw_decisions
    dropped_decisions: list[int] = []
    if isinstance(raw_decisions, list):
        cleaned_decisions = []
        for item_index, item in enumerate(raw_decisions):
            if isinstance(item, str) and not item.strip():
                dropped_decisions.append(item_index)
                continue
            if not isinstance(item, str):
                raise ContractError(
                    "INVALID_FIELD", "需求决定项必须是文本", f"{base}.decisions[{item_index}]",
                    expected="string", actual_type=type(item).__name__, value=item)
            cleaned_decisions.append(item)
    elif isinstance(raw_decisions, str) and not raw_decisions.strip():
        cleaned_decisions = []
        dropped_decisions.append(0)
    if dropped_decisions and cleanup_log is not None:
        cleanup_log.append({
            "path": f"{base}.decisions",
            "action": "dropped_blank_strings",
            "indices": dropped_decisions,
            "count": len(dropped_decisions),
        })
    text = _text(row.get("text") or row.get("name") or row.get("user_goal"), f"{base}.text")
    name = _text(row.get("name") or _short(text), f"{base}.name")
    priority = row.get("priority") if row.get("priority") in PRIORITIES else "should"
    preconditions = _text_list(row.get("preconditions"), f"{base}.preconditions")
    external_dependencies = _text_list(row.get("external_dependencies"), f"{base}.external_dependencies")
    external_dependencies, preconditions = _separate_runtime_dependencies(
        external_dependencies, preconditions)
    from .snapshot import merge_acceptance_duplicates

    raw_acceptance_value = row.get("acceptance")
    if raw_acceptance_value is None:
        raw_acceptance: list[str] = []
    elif isinstance(raw_acceptance_value, str):
        raw_acceptance = [_text(raw_acceptance_value, f"{base}.acceptance")]
    elif isinstance(raw_acceptance_value, list):
        raw_acceptance = []
        for item_index, item in enumerate(raw_acceptance_value):
            if isinstance(item, dict):
                item_text = item.get("text") or item.get("value") or item.get("content") or ""
                text_value = _text(item_text, f"{base}.acceptance[{item_index}]")
            else:
                text_value = _text(item, f"{base}.acceptance[{item_index}]")
            if text_value:
                raw_acceptance.append(text_value)
    else:
        raise ContractError("INVALID_FIELD", "必须是数组或文本", f"{base}.acceptance",
                            expected="array or string",
                            actual_type=type(raw_acceptance_value).__name__,
                            value=raw_acceptance_value)
    stored_acceptance_ids = [str(item) for item in (row.get("acceptance_ids") or [])
                             if str(item).strip()]
    kept_acceptance, kept_acceptance_ids, acceptance_merges = merge_acceptance_duplicates(
        raw_acceptance, stored_acceptance_ids,
        requirement_id=req_id or str(row.get("id") or ""))
    result = {
        "id": req_id or str(row.get("id") or ""),
        "name": name,
        "text": text,
        "user_goal": _text(row.get("user_goal") or text, f"{base}.user_goal"),
        "priority": priority,
        "actors": _text_list(row.get("actors"), f"{base}.actors"),
        "preconditions": preconditions,
        "external_dependencies": external_dependencies,
        "trigger": _text(row.get("trigger"), f"{base}.trigger", required=False),
        "normal_flow": _text_list(row.get("normal_flow"), f"{base}.normal_flow"),
        "exceptions": _text_list(row.get("exceptions"), f"{base}.exceptions"),
        "rules": _text_list(row.get("rules"), f"{base}.rules"),
        "acceptance": kept_acceptance,
        "sources": _text_list(row.get("sources"), f"{base}.sources") or ["idea"],
        "decisions": _text_list(cleaned_decisions, f"{base}.decisions"),
        "assumptions": _text_list(row.get("assumptions"), f"{base}.assumptions"),
    }
    if acceptance_merges:
        result["acceptance_merges"] = deepcopy(acceptance_merges)
    result["acceptance_ids"] = acceptance_item_ids({
        "id": result.get("id"), "acceptance": result["acceptance"],
        "acceptance_ids": kept_acceptance_ids,
        "acceptance_id_seq": row.get("acceptance_id_seq") or 0,
        "acceptance_history": row.get("acceptance_history") or [],
    })
    for merge in result.get("acceptance_merges") or []:
        idx = int(merge.get("kept_index") or 0)
        if not merge.get("kept_id") and 0 <= idx < len(result["acceptance_ids"]):
            merge["kept_id"] = result["acceptance_ids"][idx]
    result["acceptance_id_seq"] = _acceptance_seq({
        "id": result.get("id"), "acceptance_ids": result["acceptance_ids"],
        "acceptance_id_seq": row.get("acceptance_id_seq") or 0,
        "acceptance_history": row.get("acceptance_history") or [],
    })
    if row.get("acceptance_history"):
        result["acceptance_history"] = deepcopy(row.get("acceptance_history") or [])
    for key in ("name", "text", "user_goal", "trigger", "normal_flow", "exceptions",
                "rules", "acceptance", "preconditions", "external_dependencies",
                "sources", "decisions", "assumptions"):
        result[key] = _normalize_requirement_refs(result[key])
    return result


def normalize_assumption(row: Any, index: int) -> dict[str, Any]:
    if isinstance(row, str):
        text, verify = row, "在实现或验收前验证"
    elif isinstance(row, dict):
        text = _text(row.get("text"), f"assumptions[{index}].text")
        verify = _text(row.get("verify_by"), f"assumptions[{index}].verify_by", required=False) or "在实现或验收前验证"
    else:
        raise ContractError("INVALID_FIELD", "假设必须是对象", f"assumptions[{index}]")
    return {"id": f"ASM-{index + 1:03d}", "text": text, "verify_by": verify,
            "status": "unverified", "source": "baseline"}


def normalize_decision(row: Any, index: int) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ContractError("INVALID_FIELD", "决策必须是对象", f"decisions[{index}]")
    policy = str(row.get("policy") or "default")
    if policy not in POLICIES:
        policy = "default"
    return {
        "id": f"BDEC-{index + 1:03d}",
        "scope": _text(row.get("scope"), f"decisions[{index}].scope"),
        "choice": _text(row.get("choice"), f"decisions[{index}].choice"),
        "reason": _text(row.get("reason"), f"decisions[{index}].reason"),
        "policy": policy,
        "decision_key": str(row.get("decision_key") or "").strip(),
        "requirement_id": str(row.get("requirement_id") or ""),
        "issue_id": str(row.get("issue_id") or ""),
    }


def _parsed_explicit(idea: str, constraints: list[str] | None) -> tuple[list[str], list[str]]:
    from .snapshot import parse_items

    requirements: list[str] = []
    constraint_rows: list[str] = []
    for item in parse_items(idea):
        if item["type"] == "requirement":
            requirements.append(item["text"])
        elif item["type"] == "constraint":
            constraint_rows.append(item["text"])
    for value in constraints or []:
        clean = str(value).strip()
        if clean and clean not in constraint_rows:
            constraint_rows.append(clean)
    return requirements, constraint_rows


_CLAUSE_STOP = ("做一个", "我想做", "想要", "想做一个", "必须", "需要", "支持",
                "可以", "能够", "实现", "并且", "同时", "以及", "应该")


def _clause_grams(text: str) -> set[str]:
    clean = re.sub(r"[^\w一-鿿]+", " ", str(text or ""))
    for word in _CLAUSE_STOP:
        clean = clean.replace(word, " ")
    grams: set[str] = set()
    for chunk in clean.split():
        if len(chunk) < 2:
            continue
        grams.update(chunk[index:index + 2] for index in range(len(chunk) - 1))
    return grams


def _clause_covered(clause: str, requirements: list[dict[str, Any]]) -> bool:
    grams = _clause_grams(clause)
    if not grams:
        return True
    corpus = " ".join(
        f"{row.get('name', '')} {row.get('text', '')} {' '.join(row.get('normal_flow') or [])} "
        f"{' '.join(row.get('rules') or [])} {' '.join(row.get('acceptance') or [])}"
        for row in requirements
    )
    corpus_grams = _clause_grams(corpus)
    # 明确要求的关键二元词至少要有命中，避免仅共享“计算/系统”就误判覆盖。
    return bool(grams & corpus_grams)


def _issues_similar(left: str, right: str) -> bool:
    grams_left, grams_right = _clause_grams(left), _clause_grams(right)
    if not grams_left or not grams_right:
        return re.sub(r"\s+", "", str(left)).lower() == re.sub(r"\s+", "", str(right)).lower()
    return len(grams_left & grams_right) / min(len(grams_left), len(grams_right)) >= 0.5


def _explicit_clauses(text: str) -> list[str]:
    parts = [part.strip() for part in re.split(r"[，,。；;！!？?]", str(text or "")) if part.strip()]
    return parts or [str(text or "").strip()]


def _all_clauses_covered(text: str, requirements: list[dict[str, Any]]) -> bool:
    return all(_clause_covered(clause, requirements) for clause in _explicit_clauses(text))


def _explicit_missing(idea: str, constraints: list[str] | None,
                      requirements: list[dict[str, Any]]) -> list[str]:
    explicit, _ = _parsed_explicit(idea, constraints)
    missing: list[str] = []
    for text in explicit:
        for clause in _explicit_clauses(text):
            if not _clause_covered(clause, requirements):
                missing.append(clause)
    return missing


def _covered(text: str, requirements: list[dict[str, Any]]) -> bool:
    return _all_clauses_covered(text, requirements)


def mock_baseline_output(idea: str, constraints: list[str] | None = None,
                         answers: dict[str, str] | None = None) -> dict[str, Any]:
    """离线的结构化初稿；故意先不补异常与验收，让审查—修订闭环真正运行。"""
    explicit, constraint_rows = _parsed_explicit(idea, constraints)
    if not explicit:
        explicit = [_short(idea, 40) or "完成用户提出的核心流程"]
    target_users: list[str] = []
    for token in ("学生", "教师", "管理员", "商家", "志愿者", "开发者", "普通用户"):
        if token in idea:
            target_users.append(token)
    if not target_users:
        target_users = ["普通用户"]
    platform = []
    if any(word in idea for word in ("终端", "命令行", "CLI", "cli")):
        platform.append("命令行终端")
    if any(word in idea for word in ("网页", "Web", "web", "浏览器")):
        platform.append("浏览器网页")
    if not platform:
        platform.append("未指定平台（按默认假设处理）")
    requirements = []
    for text in explicit:
        requirements.append({
            "name": _short(text),
            "text": text,
            "user_goal": text,
            "priority": "must" if "必须" in text else "should",
            "actors": list(target_users),
            "preconditions": [],
            "external_dependencies": [],
            "trigger": f"用户发起「{_short(text)}」相关操作",
            "normal_flow": [text],
            "exceptions": [],
            "rules": [],
            "acceptance": [],
            "sources": ["idea"],
            "decisions": [],
            "assumptions": [],
        })
    assumptions = []
    if target_users == ["普通用户"]:
        assumptions.append({
            "text": "目标用户按普通用户处理，待真实使用场景验证",
            "verify_by": "首轮试用时记录实际使用人群与场景",
        })
    decisions = []
    for key, value in (answers or {}).items():
        if str(value or "").strip():
            decisions.append({
                "scope": f"用户补充 {key}", "choice": str(value).strip(),
                "reason": "吸收用户主动补充的约束，在轮次边界更新当前需求稿",
                "policy": "hard_constraint", "requirement_id": "",
            })
    return {
        "product": {
            "goal": idea.strip(),
            "target_users": target_users,
            "scenarios": [_short(idea, 60)],
            "platform": platform,
            "non_goals": [],
            "launch_conditions": [],
            "delivery_contract": _mock_delivery_contract(idea, constraints, answers),
        },
        "requirements": requirements,
        "assumptions": assumptions,
        "decisions": decisions,
        "constraints": constraint_rows,
    }


def _mock_delivery_contract(idea: str, constraints: list[str] | None = None,
                            answers: dict[str, str] | None = None) -> dict[str, Any]:
    """MockAgent 的显式交付决定；真实模型必须由提示词输出同样完整的字段。"""
    text = " ".join([str(idea or ""), *(str(item) for item in (constraints or [])),
                     *(str(item) for item in (answers or {}).values())]).lower()
    web = any(token in text for token in ("web", "网页", "浏览器", "html", "页面", "前端"))
    cli_tokens = any(token in text for token in ("命令行", "终端", "cli", "命令"))
    app_type = "web" if web and (not cli_tokens or any(
        token in text for token in ("web", "网页", "浏览器", "html", "页面"))) else "cli"
    no_backend = any(token in text for token in (
        "无后端", "不需要后端", "无需后端", "不依赖后端", "无服务器", "纯静态",
        "无服务端", "没有后端", "单文件", "file://", "双击"))
    offline = any(token in text for token in ("离线", "无网络", "不联网", "无外网", "断网"))
    single_file = any(token in text for token in ("单文件", "单个html", "单个 html", "file://"))
    user_web = web

    def decision(field: str, value: Any, source: str, reason: str) -> dict[str, Any]:
        return {"field": field, "value": value, "source": source, "reason": reason}

    if app_type == "web":
        if single_file or no_backend:
            delivery, launch, entry = "single_file", "file", "index.html"
            allows_backend = False
            artifacts = ["index.html"]
        else:
            delivery, launch, entry = "service", "http", "main.py"
            allows_backend = True
            artifacts = []
        offline = offline or not allows_backend
        allows_network = not offline if not offline else False
        if offline:
            allows_network = False
        required_artifacts = artifacts
        decisions = [
            decision("app_type", "web", "user_requirement" if user_web else "reviewed_default",
                     "原始需求明确提出网页/浏览器交互"),
            decision("interaction", "web", "user_requirement" if user_web else "reviewed_default",
                     "与 app_type 一致"),
            decision("delivery", delivery, "reviewed_default",
                     "按显式交付形态与是否需要后端选定交付方式"),
            decision("launch", launch, "reviewed_default",
                     "按交付方式选定启动方式"),
            decision("entry", entry, "reviewed_default",
                     "按交付方式选定入口文件"),
            decision("allows_backend", allows_backend, "reviewed_default",
                     "原始需求未要求后端服务时按最小可执行方案选定"),
            decision("offline", offline, "reviewed_default",
                     "按是否需要联网说明选定离线要求"),
            decision("allows_network", allows_network, "reviewed_default",
                     "离线页面不访问网络，服务型页面允许本机网络"),
            decision("allows_external_dependencies", False, "reviewed_default",
                     "首版不引入外部依赖"),
            decision("required_artifacts", required_artifacts, "reviewed_default",
                     "按交付方式列出必需产物"),
        ]
        return {
            "app_type": "web", "interaction": "web", "delivery": delivery,
            "launch": launch, "entry": entry, "allows_backend": allows_backend,
            "offline": offline, "allows_network": allows_network,
            "allows_external_dependencies": False,
            "required_artifacts": required_artifacts,
            "source": "reviewed_default" if any(
                row["source"] == "reviewed_default" for row in decisions) else "user_requirement",
            "decisions": decisions,
        }
    decisions = [
        decision("app_type", "cli", "user_requirement" if cli_tokens else "reviewed_default",
                 "原始需求未指定网页交付，按命令行工具选定"),
        decision("interaction", "cli", "user_requirement" if cli_tokens else "reviewed_default",
                 "与 app_type 一致"),
        decision("delivery", "multi_file", "reviewed_default", "命令行工具按多文件工程交付"),
        decision("launch", "command", "reviewed_default", "命令行程序通过命令启动"),
        decision("entry", "main.py", "reviewed_default", "命令行入口默认为 main.py"),
        decision("allows_backend", False, "reviewed_default", "命令行工具不包含后端服务"),
        decision("offline", True, "reviewed_default", "命令行工具默认离线运行"),
        decision("allows_network", False, "reviewed_default", "离线工具不访问网络"),
        decision("allows_external_dependencies", False, "reviewed_default",
                 "首版不引入外部依赖"),
        decision("required_artifacts", [], "reviewed_default", "未要求额外必需产物"),
    ]
    return {
        "app_type": "cli", "interaction": "cli", "delivery": "multi_file",
        "launch": "command", "entry": "main.py", "allows_backend": False,
        "offline": True, "allows_network": False,
        "allows_external_dependencies": False, "required_artifacts": [],
        "source": "reviewed_default" if any(
            row["source"] == "reviewed_default" for row in decisions) else "user_requirement",
        "decisions": decisions,
    }


def _pending_facts_text(value: Any, path: str,
                        conversions: list[dict[str, Any]] | None = None) -> str:
    """pending_facts 保持文本类型；纯字符串数组无损合并并保留原值，其他类型进入字段修复。"""
    if isinstance(value, list):
        if all(isinstance(item, str) for item in value):
            parts = [item.strip() for item in value if item.strip()]
            text = "；".join(parts) or "无"
            if conversions is not None:
                conversions.append({
                    "field": path, "original": deepcopy(value), "converted": text,
                    "rule": "string_array_joined",
                })
            return text
        raise ContractError(
            "INVALID_FIELD", "pending_facts 只能是文本或纯字符串数组，对象或混合类型需字段修复",
            path, expected="string or string[]", actual_type=type(value).__name__, value=value)
    return _text(value, path)


def _normalize_decision_table(raw: Any, requirements: list[dict[str, Any]],
                              product: dict[str, Any],
                              assumptions: list[dict[str, Any]],
                              conversions: list[dict[str, Any]] | None = None) -> dict[str, str]:
    source = raw if isinstance(raw, dict) else {}
    generated = {
        "input_form": "；".join(product.get("platform") or []) or "按各需求触发方式与正常流程执行",
        "scope": "；".join(str(row.get("name") or "") for row in requirements[:6] if row.get("name")) or product.get("goal", ""),
        "error_handling": "；".join(
            str(value) for row in requirements for value in (row.get("exceptions") or [])[:1]
        )[:200] or "异常输入给出明确错误提示（详见各需求异常与边界规则）",
        "output_rules": "；".join(
            str(value) for row in requirements for value in (row.get("acceptance") or [])[:1]
        )[:200] or "按各需求验收条件中的可观察结果输出",
        "pending_facts": "；".join(str(row.get("text") or "") for row in assumptions[:3]) or "无",
    }
    table = dict(generated)
    for key in DECISION_TABLE_KEYS:
        if key in source and source.get(key) is not None:
            raw_value = source[key]
            if key == "pending_facts":
                text = _pending_facts_text(raw_value, f"decision_table.{key}", conversions)
            else:
                text = _text(raw_value, f"decision_table.{key}", required=False)
            if text.strip():
                table[key] = text
    for key, value in source.items():
        if key not in table and isinstance(value, str) and value.strip():
            table[str(key)] = value.strip()
    return table


def normalize_baseline_output(raw: Any, *, idea: str, constraints: list[str] | None = None) -> "Baseline":
    if not isinstance(raw, dict):
        raise ContractError("INVALID_BASELINE", "需求基初稿必须是对象", "baseline")
    user_text = " ".join([str(idea or ""), *(str(item) for item in (constraints or []))])
    raw_product = raw.get("product")
    if not isinstance(raw_product, dict) or raw_product.get("delivery_contract") is None:
        raise ContractError(
            "MISSING_DELIVERY_CONTRACT",
            "需求初稿必须在 product.delivery_contract 中明确给出交互形态、交付方式、启动方式、入口、"
            "后端/网络/离线/外部依赖与必需产物；不能由程序根据 platform 推断",
            "product.delivery_contract")
    product = _normalize_product(raw_product, idea, user_text=user_text)
    requirements: list[dict[str, Any]] = []
    rows = raw.get("requirements")
    if not isinstance(rows, list):
        raise ContractError("INVALID_BASELINE", "需求基初稿必须包含 requirements 数组", "requirements")
    if not rows:
        raise ContractError("INITIAL_DRAFT_INVALID",
                            "需求初稿的 requirements 为空；请重新生成有效需求条目，不能用兜底条目继续",
                            "requirements", expected="non-empty array",
                            actual_type=type(rows).__name__, value=rows)
    cleanup_log: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        req = normalize_requirement(row, req_id=f"R-{index + 1:02d}", index=index,
                                    cleanup_log=cleanup_log)
        requirements.append(req)
    explicit, parsed_constraints = _parsed_explicit(idea, constraints)
    if not requirements:
        raise ContractError("INITIAL_DRAFT_INVALID",
                            "需求初稿没有有效需求条目；请重新生成结构化需求稿，不能用空需求兜底",
                            "requirements", expected="non-empty array",
                            actual_type=type(raw.get("requirements")).__name__,
                            value=raw.get("requirements"))
    all_constraints: list[str] = []
    for value in list(parsed_constraints) + list(raw.get("constraints") or []):
        clean = _text(value, "constraints")
        if clean and clean not in all_constraints:
            all_constraints.append(clean)
    assumptions = [normalize_assumption(row, i) for i, row in enumerate(raw.get("assumptions") or [])]
    decisions = [normalize_decision(row, i) for i, row in enumerate(raw.get("decisions") or [])]
    history = []
    for row in raw.get("history_suggestions") or []:
        if isinstance(row, dict) and str(row.get("text") or "").strip():
            history.append({
                "kind": str(row.get("kind") or "suggestion"),
                "text": _text(row.get("text"), "history_suggestions.text"),
                "outcome": str(row.get("outcome") or "not_adopted"),
                "reason": _text(row.get("reason"), "history_suggestions.reason", required=False),
            })
    table_conversions: list[dict[str, Any]] = []
    baseline = Baseline(
        idea=idea.strip(), constraints=all_constraints, product=product,
        requirements=requirements, assumptions=assumptions, decisions=decisions,
        decision_table=_normalize_decision_table(raw.get("decision_table"),
                                                 requirements, product, assumptions,
                                                 table_conversions),
        history_suggestions=history,
    )
    actions = raw.get("actions") if isinstance(raw.get("actions"), list) else []
    baseline.actions = [str(item) for item in actions if str(item).strip()]
    coverage_todos = explicit_coverage_todos(idea, constraints)
    if coverage_todos:
        for todo in coverage_todos:
            wanted = _normalized_text_space(todo.get("text"))
            matched = next((row for row in requirements
                            if wanted and wanted in _normalized_text_space(
                                json.dumps(row, ensure_ascii=False))), None)
            if matched is not None:
                todo.update({
                    "status": "resolved", "requirement_ids": [matched["id"]],
                    "resolution": {
                        "action": "linked", "requirement_ids": [matched["id"]],
                        "source_text": todo.get("text", ""),
                        "reason": "初稿需求条目已直接保留用户明确要求",
                        "actor": "coordinator", "at": now_iso(),
                    },
                })
        baseline.budget["explicit_coverage_todos"] = coverage_todos
    if table_conversions:
        baseline.budget["decision_table_conversions"] = table_conversions
        for item in table_conversions:
            cleanup_log.append({
                "path": item["field"], "action": item["rule"],
                "original": deepcopy(item["original"]), "converted": item["converted"],
            })
    if cleanup_log:
        baseline.budget["normalization_cleanups"] = cleanup_log
    return baseline


def validate_initial_draft(baseline: "Baseline") -> list[str]:
    """进入六角色审查前的确定性门禁：需求、引用、交付契约必须基本成立。"""
    problems: list[str] = []
    if not baseline.requirements:
        problems.append("没有有效需求条目")
    ids = [str(row.get("id") or "") for row in baseline.requirements]
    if any(not re.fullmatch(r"R-\d{2,}", item) for item in ids):
        problems.append("需求编号必须由程序分配为 R-01 形式")
    if len(ids) != len(set(ids)):
        problems.append("需求编号重复")
    for row in baseline.requirements:
        if not str(row.get("text") or "").strip():
            problems.append(f"{row.get('id') or '需求'} 缺少正文")
    stale = baseline.stale_references()
    if stale:
        label, token = stale[0]
        problems.append(f"存在悬空需求引用 {label}: {token}")
    contract = (baseline.product or {}).get("delivery_contract")
    if not isinstance(contract, dict) or not contract:
        problems.append("缺少交付契约")
    elif contract.get("supported") is False:
        # 显式不支持的类型不是格式问题，保留为可解释的交付契约交给门禁阻断。
        pass
    else:
        for field in DELIVERY_REQUIRED_FIELDS:
            if field not in contract or contract.get(field) is None:
                problems.append(f"交付契约缺少 {field}")
        for key in ("app_type", "interaction", "delivery", "launch", "entry"):
            if not str(contract.get(key) or "").strip():
                problems.append(f"交付契约缺少 {key}")
        for key in ("offline", "allows_backend", "allows_network",
                    "allows_external_dependencies"):
            if not isinstance(contract.get(key), bool):
                problems.append(f"交付契约 {key} 必须是布尔值")
        if not isinstance(contract.get("required_artifacts"), list):
            problems.append("交付契约 required_artifacts 必须是数组")
        if not isinstance(contract.get("decisions"), list) or not contract.get("decisions"):
            problems.append("交付契约缺少逐项字段来源/默认理由")
    return list(dict.fromkeys(problems))


def normalize_requirement_index(rows: Any) -> list[dict[str, str]]:
    if not isinstance(rows, list) or not rows:
        raise ContractError("INVALID_FIELD", "requirement_index 必须是非空数组",
                            "requirement_index", expected="non-empty array",
                            actual_type=type(rows).__name__, value=rows)
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        path = f"requirement_index[{index}]"
        if isinstance(row, str):
            text = row.strip()
            match = re.match(r"^(R-\d{2,})\s*[:：-]?\s*(.*)$", text)
            rid = match.group(1) if match else f"R-{index + 1:02d}"
            name = (match.group(2) if match else text).strip() or f"需求 {index + 1}"
            row = {"id": rid, "name": name}
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "需求索引项必须是对象", path)
        rid = str(row.get("id") or "").strip()
        if not re.fullmatch(r"R-\d{2,}", rid):
            raise ContractError("INVALID_FIELD", "需求索引编号必须形如 R-01", f"{path}.id",
                                expected="R-01", value=row.get("id"))
        if rid in seen:
            raise ContractError("DUPLICATE_REQUIREMENT", f"需求索引编号重复：{rid}",
                                f"{path}.id", value=rid)
        seen.add(rid)
        name = _text(row.get("name") or row.get("title") or row.get("text"),
                     f"{path}.name", required=False) or rid
        priority = row.get("priority") if row.get("priority") in PRIORITIES else "should"
        result.append({"id": rid, "name": name[:80], "priority": priority})
    return result


def requirement_row_complete(row: Any) -> bool:
    if not isinstance(row, dict) or not str(row.get("id") or "").strip():
        return False
    if not str(row.get("text") or row.get("name") or "").strip():
        return False
    acceptance = row.get("acceptance")
    flow = row.get("normal_flow")
    return (isinstance(acceptance, list) and bool([x for x in acceptance if str(x).strip()])
            and isinstance(flow, list) and bool([x for x in flow if str(x).strip()]))


def explicit_coverage_todos(idea: str, constraints: list[str] | None = None) -> list[dict[str, Any]]:
    explicit, _ = _parsed_explicit(idea, constraints)
    todos: list[dict[str, Any]] = []
    seen: set[str] = set()
    for text in explicit:
        clean = str(text or "").strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        todos.append({
            "id": f"COV-{len(todos) + 1:03d}",
            "text": clean,
            "source": "idea",
            "status": "pending",
            "requirement_ids": [],
            "resolution": None,
            "created_at": now_iso(),
        })
    return todos


def _normalized_text_space(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def mock_coverage_todo_output(context: dict[str, Any]) -> dict[str, Any]:
    """离线覆盖分析：只按原话是否被现有条目直接保留来关联或补全，不做关键词推断。"""
    draft = context.get("requirement_draft") if isinstance(context.get("requirement_draft"), dict) else {}
    requirements = [row for row in (draft.get("requirements") or []) if isinstance(row, dict)]
    product = draft.get("product") if isinstance(draft.get("product"), dict) else {}
    actors = list(product.get("target_users") or ["普通用户"])
    decisions: list[dict[str, Any]] = []
    for todo in context.get("coverage_todos") or []:
        if not isinstance(todo, dict):
            continue
        todo_id = str(todo.get("id") or "")
        text = str(todo.get("text") or "").strip()
        own_id = str(todo.get("requirement_id") or "").strip()
        haystack = _normalized_text_space(text)
        linked_id = ""
        if not own_id and haystack:
            linked_id = next((
                str(row.get("id")) for row in requirements
                if row.get("id") and haystack in _normalized_text_space(
                    json.dumps(row, ensure_ascii=False))
            ), "")
        if linked_id:
            decisions.append({
                "id": todo_id, "disposition": "linked", "requirement_ids": [linked_id],
                "reason": "现有需求条目已直接保留用户原话",
            })
            continue
        if not own_id and requirements:
            decisions.append({
                "id": todo_id, "disposition": "linked",
                "requirement_ids": [str(row.get("id")) for row in requirements
                                    if row.get("id")],
                "reason": "离线模板将明确要求关联到现有需求条目",
            })
            continue
        source_row = next((row for row in requirements
                           if own_id and str(row.get("id")) == own_id), {})
        base_text = text or str(source_row.get("text") or source_row.get("name") or "").strip()
        requirement = {
            "name": str(source_row.get("name") or _short(base_text) or "用户明确要求"),
            "text": base_text,
            "user_goal": str(source_row.get("user_goal") or base_text),
            "priority": source_row.get("priority") if source_row.get("priority") in PRIORITIES else "must",
            "actors": list(source_row.get("actors") or actors),
            "preconditions": list(source_row.get("preconditions") or []),
            "external_dependencies": list(source_row.get("external_dependencies") or []),
            "trigger": str(source_row.get("trigger") or f"用户发起「{_short(base_text)}」相关操作"),
            "normal_flow": list(source_row.get("normal_flow") or [base_text]),
            "exceptions": list(source_row.get("exceptions") or ["输入缺失或非法时给出明确提示"]),
            "rules": list(source_row.get("rules") or [base_text]),
            "acceptance": list(source_row.get("acceptance") or [default_acceptance(base_text)]),
        }
        decisions.append({
            "id": todo_id, "disposition": ("completed" if own_id else "new"),
            "requirement": requirement,
            "reason": "补全已有需求条目" if own_id else "按用户原话生成完整需求条目",
        })
    return {"decisions": decisions}


def normalize_coverage_todo_output(raw: Any, *, context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "覆盖分析输出必须是对象", "decisions")
    rows = raw.get("decisions")
    if not isinstance(rows, list) or not rows:
        raise ContractError("INVALID_OUTPUT", "覆盖分析必须返回非空 decisions 数组",
                            "decisions", expected="non-empty array")
    todos = [row for row in (context.get("coverage_todos") or [])
             if isinstance(row, dict) and row.get("id")]
    todo_by_id = {str(row["id"]): row for row in todos}
    draft = context.get("requirement_draft") if isinstance(context.get("requirement_draft"), dict) else {}
    existing_ids = {str(row.get("id")) for row in (draft.get("requirements") or [])
                    if isinstance(row, dict) and row.get("id")}
    existing_ids |= {str(item) for item in (context.get("requirement_ids") or []) if str(item).strip()}
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        path = f"decisions[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "覆盖决策必须是对象", path)
        todo_id = str(row.get("id") or "").strip()
        todo = todo_by_id.get(todo_id)
        if todo is None:
            raise ContractError("UNKNOWN_COVERAGE_TODO",
                                f"未知覆盖待办 {todo_id or '（空）'}", f"{path}.id")
        if todo_id in seen:
            raise ContractError("DUPLICATE_COVERAGE_TODO",
                                f"覆盖待办重复处理：{todo_id}", f"{path}.id")
        seen.add(todo_id)
        disposition = str(row.get("disposition") or row.get("action") or "").strip().lower()
        reason = _text(row.get("reason"), f"{path}.reason")
        own_id = str(todo.get("requirement_id") or "").strip()
        if disposition == "linked":
            raw_ids = row.get("requirement_ids")
            if raw_ids is None and row.get("requirement_id"):
                raw_ids = [row.get("requirement_id")]
            if isinstance(raw_ids, str):
                raw_ids = [raw_ids]
            if not isinstance(raw_ids, list) or not raw_ids:
                raise ContractError("INVALID_FIELD", "linked 必须给出非空 requirement_ids",
                                    f"{path}.requirement_ids")
            ids: list[str] = []
            for raw_id in raw_ids:
                rid = str(raw_id or "").strip()
                if not rid:
                    raise ContractError("INVALID_FIELD", "requirement_ids 不能包含空编号",
                                        f"{path}.requirement_ids")
                if own_id and rid == own_id:
                    raise ContractError("INVALID_FIELD", "覆盖待办不能只关联自身条目",
                                        f"{path}.requirement_ids")
                if existing_ids and rid not in existing_ids:
                    raise ContractError("UNKNOWN_REQUIREMENT",
                                        f"关联了不存在的需求 {rid}", f"{path}.requirement_ids")
                if rid not in ids:
                    ids.append(rid)
            result.append({
                "id": todo_id, "disposition": "linked",
                "requirement_ids": ids, "reason": reason,
            })
            continue
        if disposition not in {"new", "completed"}:
            raise ContractError("INVALID_ENUM", "disposition 必须是 linked/new/completed",
                                f"{path}.disposition", value=disposition)
        if own_id:
            disposition = "completed"
        elif disposition == "completed":
            disposition = "new"
        raw_req = row.get("requirement")
        if not isinstance(raw_req, dict):
            raise ContractError("INVALID_FIELD",
                                "new/completed 必须提供完整 requirement 对象",
                                f"{path}.requirement")
        candidate = deepcopy(raw_req)
        candidate.pop("id", None)
        candidate.pop("sources", None)
        target_id = own_id or "R-00"
        normalized = normalize_requirement({**candidate, "id": target_id},
                                           req_id=target_id, index=0)
        missing = requirement_draft_missing_fields(normalized)
        if not normalized.get("exceptions") and "exceptions" not in missing:
            missing.append("exceptions")
        todo_text = str(todo.get("text") or "").strip()
        if todo_text and _normalized_text_space(todo_text) not in _normalized_text_space(
                normalized.get("text") or ""):
            raise ContractError("COVERAGE_TEXT_LOST",
                                f"需求必须保留用户原话「{todo_text}」", f"{path}.requirement.text")
        if missing:
            raise ContractError("INCOMPLETE_REQUIREMENT",
                                f"覆盖待办 {todo_id} 的需求仍缺少字段：{'、'.join(missing)}",
                                f"{path}.requirement")
        result.append({
            "id": todo_id, "disposition": disposition,
            "requirement": normalized, "reason": reason,
        })
    missing_todos = sorted(set(todo_by_id) - seen)
    if missing_todos:
        raise ContractError("INCOMPLETE_COVERAGE_REVIEW",
                            "覆盖分析未处理全部待办：" + "、".join(missing_todos),
                            "decisions")
    return {"decisions": result}


def _requirement_referenced(baseline: "Baseline", rid: str) -> bool:
    pattern = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(rid)}(?![A-Za-z0-9-])")
    for index, row in enumerate(baseline.requirements):
        if str(row.get("id") or "") == rid:
            continue
        if pattern.search(json.dumps(row, ensure_ascii=False)):
            return True
    for key in ("product", "assumptions", "decisions", "decision_table",
                "conditions", "issues", "revisions", "constraint_review_candidates"):
        if pattern.search(json.dumps(getattr(baseline, key) or {}, ensure_ascii=False)):
            return True
    return False


def apply_coverage_todo_decisions(baseline: "Baseline", decisions: list[dict[str, Any]], *,
                                  bump_version: bool = False,
                                  actor: str = "coordinator") -> dict[str, Any]:
    candidate = deepcopy(baseline)
    todos = candidate.budget.setdefault("explicit_coverage_todos", [])
    by_id = {str(row.get("id")): row for row in todos
             if isinstance(row, dict) and row.get("id")}
    created: list[str] = []
    updated: list[str] = []
    removed: list[str] = []
    resolved_todos: list[str] = []
    changed_requirements = False
    at = now_iso()
    for decision in decisions:
        todo = by_id.get(str(decision.get("id")))
        if todo is None:
            raise ContractError("UNKNOWN_COVERAGE_TODO",
                                f"未知覆盖待办 {decision.get('id')}", "coverage_todos")
        disposition = str(decision.get("disposition") or "")
        own_id = str(todo.get("requirement_id") or "").strip()
        if disposition == "linked":
            ids = [str(item) for item in (decision.get("requirement_ids") or [])]
            if own_id:
                if _requirement_referenced(candidate, own_id):
                    raise ContractError(
                        "COVERAGE_REQUIREMENT_REFERENCED",
                        f"需求 {own_id} 仍被其他内容引用，不能作为重复空壳移除",
                        "requirements")
                index = next((i for i, row in enumerate(candidate.requirements)
                              if str(row.get("id")) == own_id), None)
                if index is None:
                    raise ContractError("UNKNOWN_REQUIREMENT",
                                        f"找不到需求 {own_id}", "requirements")
                candidate.requirements.pop(index)
                removed.append(own_id)
                changed_requirements = True
            todo.update({
                "status": "resolved", "requirement_ids": ids,
                "resolution": {
                    "action": "linked", "requirement_ids": ids,
                    "removed_requirement_id": own_id,
                    "source_text": todo.get("text", ""),
                    "reason": decision.get("reason", ""),
                    "actor": actor, "at": at,
                },
            })
            resolved_todos.append(str(todo.get("id")))
            continue
        if disposition not in {"new", "completed"}:
            raise ContractError("INVALID_ENUM", "覆盖决策类型无效", "disposition")
        requirement = decision.get("requirement")
        if not isinstance(requirement, dict):
            raise ContractError("INVALID_FIELD", "覆盖决策缺少 requirement", "requirement")
        if own_id:
            index = next((i for i, row in enumerate(candidate.requirements)
                          if str(row.get("id")) == own_id), None)
            if index is None:
                raise ContractError("UNKNOWN_REQUIREMENT",
                                    f"找不到需求 {own_id}", "requirements")
            existing = candidate.requirements[index]
            sources = list(existing.get("sources") or ["explicit:idea"])
            row = normalize_requirement({**requirement, "id": own_id, "sources": sources},
                                        req_id=own_id, index=index)
            candidate.requirements[index] = row
            updated.append(own_id)
            changed_requirements = True
            todo.update({
                "status": "resolved", "requirement_ids": [own_id],
                "resolution": {
                    "action": "completed", "requirement_ids": [own_id],
                    "source_text": todo.get("text", ""),
                    "reason": decision.get("reason", ""),
                    "actor": actor, "at": at,
                },
            })
        else:
            rid = candidate.next_requirement_id()
            row = normalize_requirement({**requirement, "id": rid, "sources": ["explicit:idea"]},
                                        req_id=rid, index=len(candidate.requirements))
            candidate.requirements.append(row)
            created.append(rid)
            changed_requirements = True
            todo.update({
                "status": "resolved", "requirement_ids": [rid],
                "resolution": {
                    "action": "created", "requirement_ids": [rid],
                    "source_text": todo.get("text", ""),
                    "reason": decision.get("reason", ""),
                    "actor": actor, "at": at,
                },
            })
        resolved_todos.append(str(todo.get("id")))
    if changed_requirements and (bump_version or candidate.reviews
                                 or candidate.version > 1
                                 or candidate.status == "published"):
        candidate.version = int(candidate.version or 0) + 1
        candidate.gate = None
        candidate.status = "draft"
    if changed_requirements:
        candidate.budget["explicit_coverage_resolutions"] = [
            *(candidate.budget.get("explicit_coverage_resolutions") or []),
            {
                "actor": actor, "at": at, "created": created, "updated": updated,
                "removed": removed, "baseline_version": candidate.version,
                "baseline_hash": candidate.hash,
            },
        ][-20:]
    for todo in todos:
        if not isinstance(todo, dict) or todo.get("status") != "resolved":
            continue
        resolution = todo.get("resolution")
        if isinstance(resolution, dict):
            resolution.setdefault("baseline_version", candidate.version)
            resolution.setdefault("baseline_hash", candidate.hash)
    baseline.__dict__.update(candidate.__dict__)
    return {
        "resolved_todo_ids": resolved_todos,
        "created_requirement_ids": created,
        "updated_requirement_ids": updated,
        "removed_requirement_ids": removed,
        "requirement_changed": changed_requirements,
    }


NON_BATCH_REQUIREMENT_SOURCES = {
    "coordinator", "change_request", "human", "coverage_todo", "discussion",
    "project_supplement",
}


def requirement_is_batch_origin(row: Any, index_ids: set[str] | None = None) -> bool:
    if not isinstance(row, dict):
        return False
    sources = {str(item).strip() for item in (row.get("sources") or []) if str(item).strip()}
    if any(source.startswith("explicit:") or source in NON_BATCH_REQUIREMENT_SOURCES
           for source in sources):
        return False
    if index_ids is not None:
        return str(row.get("id") or "") in index_ids
    return True


def requirement_draft_missing_fields(row: Any) -> list[str]:
    """初稿需求必须带完整正文字段与类型；修订补丁可与初稿使用不同规则。"""
    if not isinstance(row, dict):
        return ["requirements"]
    missing: list[str] = []
    for field_name in ("name", "text", "actors", "trigger", "normal_flow",
                       "exceptions", "rules", "acceptance"):
        if field_name not in row:
            missing.append(field_name)
            continue
        value = row.get(field_name)
        if field_name in {"actors", "normal_flow", "exceptions", "rules", "acceptance"}:
            if not isinstance(value, list):
                missing.append(field_name)
            elif field_name in {"actors", "normal_flow", "acceptance"} and not [
                    item for item in value if str(item).strip()]:
                missing.append(field_name)
        elif not str(value or "").strip():
            missing.append(field_name)
    return missing


def normalize_baseline_outline_output(data: Any, *,
                                      context: dict[str, Any] | None = None) -> dict[str, Any]:
    """校验初稿骨架/单批输出；完整初稿继续走原有 normalize_baseline_output。"""
    if not isinstance(data, dict):
        raise ContractError("INVALID_OUTPUT", "初稿骨架必须是对象", "baseline")
    index = data.get("requirement_index")
    requirements = data.get("requirements")
    if index is None:
        if isinstance(requirements, list):
            return data
        raise ContractError("INITIAL_DRAFT_INVALID",
                            "初稿必须提供 requirement_index 或 requirements",
                            "requirement_index", expected="non-empty array",
                            actual_type=type(index).__name__)
    if not isinstance(data.get("product"), dict):
        raise ContractError("INVALID_BASELINE", "初稿骨架必须包含 product 对象", "product",
                            expected="object", actual_type=type(data.get("product")).__name__)
    if requirements is not None and not isinstance(requirements, list):
        raise ContractError("INVALID_FIELD", "requirements 必须是数组", "requirements",
                            expected="array", actual_type=type(requirements).__name__)
    result = deepcopy(data)
    result["requirement_index"] = normalize_requirement_index(index)
    result["requirements"] = list(requirements or [])
    if not isinstance(result.get("decision_table"), dict):
        result["decision_table"] = {}
    return result


def normalize_baseline_batch_output(data: Any, *,
                                    context: dict[str, Any]) -> dict[str, Any]:
    """批次只能返回授权需求编号的字段，不得修改产品形态或全局决定。"""
    if not isinstance(data, dict):
        raise ContractError("INVALID_OUTPUT", "需求批次输出必须是对象", "requirements")
    if "batch" in data and isinstance(data["batch"], dict) and "requirements" not in data:
        data = data["batch"]
    extra = sorted(set(data) - {"requirements", "batch_id"})
    if extra:
        raise ContractError(
            "UNAUTHORIZED_PATCH",
            f"需求批次只能返回 requirements，不得包含 {extra[0]}",
            extra[0], expected=["requirements"], value=list(data))
    expected_batch = str(context.get("batch_id") or "").strip()
    if data.get("batch_id") and expected_batch and str(data["batch_id"]) != expected_batch:
        raise ContractError("BATCH_ID_MISMATCH",
                            f"批次编号应为 {expected_batch}", "batch_id",
                            expected=expected_batch, value=data.get("batch_id"))
    allowed_ids = [str(item) for item in (context.get("batch_requirement_ids") or [])]
    rows = data.get("requirements")
    if not isinstance(rows, list) or not rows:
        raise ContractError("INVALID_OUTPUT", "批次必须返回非空 requirements",
                            "requirements", expected=allowed_ids,
                            actual_type=type(rows).__name__)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        path = f"requirements[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "批次需求条目必须是对象", path,
                                expected="object", actual_type=type(row).__name__)
        rid = str(row.get("id") or "").strip()
        if not rid:
            raise ContractError("MISSING_FIELD", "批次需求缺少 id", f"{path}.id",
                                expected="R-01", actual_type=type(row.get("id")).__name__)
        if allowed_ids and rid not in allowed_ids:
            raise ContractError("UNAUTHORIZED_PATCH",
                                f"批次不得修改未授权需求 {rid}", f"{path}.id",
                                expected=allowed_ids, value=rid)
        if rid in seen:
            raise ContractError("DUPLICATE_REQUIREMENT", f"批次内需求编号重复：{rid}",
                                f"{path}.id", value=rid)
        seen.add(rid)
        missing_fields = requirement_draft_missing_fields(row)
        if missing_fields:
            raise ContractError(
                "INCOMPLETE_REQUIREMENT",
                f"需求批次 {rid} 的初稿条目缺少必需字段或类型错误：{'、'.join(missing_fields)}",
                f"{path}.{missing_fields[0]}",
                expected=["name", "text", "actors", "trigger", "normal_flow",
                          "exceptions", "rules", "acceptance"],
                value=missing_fields)
        result.append(row)
    missing = [item for item in allowed_ids if item not in seen]
    if missing:
        raise ContractError("BATCH_INCOMPLETE",
                            f"批次遗漏需求：{'、'.join(missing)}", "requirements",
                            expected=allowed_ids, value=sorted(seen))
    out = deepcopy(data)
    out["requirements"] = result
    if expected_batch:
        out["batch_id"] = expected_batch
    return out


def _ref_tokens(ref: str) -> list[Any]:
    tokens: list[Any] = []
    for name, index in re.findall(r"([A-Za-z_][A-Za-z0-9_-]*)|\[(\d+)\]", str(ref or "")):
        tokens.append(int(index) if index else name)
    return tokens


def _draft_path_exists(draft: dict[str, Any], ref: str) -> bool:
    if not isinstance(draft, dict):
        return False
    ref = str(ref or "").strip()
    if not ref:
        return False
    if ref == "product":
        return isinstance(draft.get("product"), dict)
    if ref.startswith("product."):
        current: Any = draft.get("product")
        for token in _ref_tokens(ref)[1:]:
            if isinstance(current, dict) and token in current:
                current = current[token]
            else:
                return False
        return True
    if ref.startswith("R-"):
        tokens = _ref_tokens(ref)
        if not tokens:
            return False
        req = next((row for row in draft.get("requirements") or []
                    if isinstance(row, dict) and row.get("id") == tokens[0]), None)
        if req is None:
            return False
        if len(tokens) == 1:
            return True
        if not isinstance(tokens[1], str):
            return False
        if tokens[1] in req:
            return True
        field_aliases = {
            "flow": ("normal_flow", "trigger", "actors"),
            "boundary": ("exceptions",),
            "behavior": ("rules", "exceptions", "acceptance"),
        }
        aliases = field_aliases.get(tokens[1]) or ()
        return any(isinstance(alias_key, str) and alias_key in req and req.get(alias_key)
                   is not None for alias_key in aliases)
    if ref.startswith("BDEC:") or ref.startswith("BDEC-"):
        body = ref.split(":", 1)[-1] if ":" in ref else ref
        decision_id, _, field_name = body.partition(".")
        row = next((item for item in draft.get("decisions") or []
                    if isinstance(item, dict) and item.get("id") == decision_id), None)
        if row is None:
            return False
        return (not field_name) or field_name in row
    if ref.startswith("decision_table."):
        return ref.split(".", 1)[1] in (draft.get("decision_table") or {})
    if ref.startswith("ASM-") or ref.startswith("ASM:"):
        body = ref.split(":", 1)[-1] if ":" in ref else ref
        asm_id, _, field_name = body.partition(".")
        row = next((item for item in draft.get("assumptions") or []
                    if isinstance(item, dict) and item.get("id") == asm_id), None)
        if row is None:
            return False
        return (not field_name) or field_name in row
    return False


def _canonicalize_short_ref(ref: str, draft: dict[str, Any] | None) -> str:
    """将唯一且明确存在的短引用规范成完整路径，歧义引用保持原样交给校验拒绝。"""
    if not draft or not isinstance(ref, str):
        return ref
    text = ref.strip()
    if text.startswith("decision_table:"):
        text = "decision_table." + text.split(":", 1)[1]
    if text.startswith(("product.", "decision_table.", "R-", "ASM-", "BDEC")):
        return text
    candidates: list[str] = []
    product = draft.get("product") if isinstance(draft.get("product"), dict) else {}
    table = draft.get("decision_table") if isinstance(draft.get("decision_table"), dict) else {}
    if text in PRODUCT_FIELDS and text in product:
        candidates.append(f"product.{text}")
    if text in DECISION_TABLE_KEYS and text in table:
        candidates.append(f"decision_table.{text}")
    return candidates[0] if len(candidates) == 1 else text


def target_catalog(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """统一目标目录：每个合法目标明确所属需求、类型和允许用途。"""
    draft = context.get("requirement_draft") if isinstance(context.get("requirement_draft"), dict) else {}
    catalog: dict[str, dict[str, Any]] = {}
    for row in draft.get("requirements") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        req_id = str(row.get("id"))
        catalog[req_id] = {
            "requirement_id": req_id, "kind": "requirement",
            "allowed_uses": ["requirement_refs", "target_refs"],
        }
        for field_name in REQUIREMENT_FIELDS:
            if field_name in row:
                catalog[f"{req_id}.{field_name}"] = {
                    "requirement_id": req_id, "kind": "requirement_field",
                    "field": field_name, "allowed_uses": ["target_refs"],
                }
    product = draft.get("product") if isinstance(draft.get("product"), dict) else {}
    if product:
        catalog["product"] = {
            "requirement_id": "product", "kind": "product",
            "allowed_uses": ["requirement_refs", "target_refs"],
        }
        for field_name in PRODUCT_FIELDS:
            if field_name in product:
                catalog[f"product.{field_name}"] = {
                    "requirement_id": "product", "kind": "product_field",
                    "field": field_name, "allowed_uses": ["target_refs"],
                }
    table = draft.get("decision_table") if isinstance(draft.get("decision_table"), dict) else {}
    for key in table:
        catalog[f"decision_table.{key}"] = {
            "requirement_id": "product", "kind": "decision_table",
            "field": str(key), "allowed_uses": ["target_refs"],
        }
    for decision in draft.get("decisions") or []:
        if not isinstance(decision, dict) or not decision.get("id"):
            continue
        decision_id = str(decision["id"])
        catalog[decision_id] = {
            "requirement_id": "product", "kind": "decision",
            "allowed_uses": ["target_refs", "evidence_refs"],
        }
        for field_name in ("scope", "choice", "reason", "policy", "decision_key",
                           "requirement_id"):
            if field_name in decision:
                catalog[f"{decision_id}.{field_name}"] = {
                    "requirement_id": "product", "kind": "decision_field",
                    "field": field_name, "allowed_uses": ["target_refs"],
                }
    for assumption in draft.get("assumptions") or []:
        if not isinstance(assumption, dict) or not assumption.get("id"):
            continue
        assumption_id = str(assumption["id"])
        catalog[assumption_id] = {
            "requirement_id": "product", "kind": "assumption",
            "allowed_uses": ["target_refs", "evidence_refs"],
        }
        for field_name in ("text", "verify_by", "status"):
            if field_name in assumption:
                catalog[f"{assumption_id}.{field_name}"] = {
                    "requirement_id": "product", "kind": "assumption_field",
                    "field": field_name, "allowed_uses": ["target_refs"],
                }
    return catalog


def allowed_references(context: dict[str, Any]) -> dict[str, Any]:
    """由实际上下文推导提示与校验共用的合法引用集合，避免维护两套枚举。"""
    if context.get("task_view") == "verification":
        draft = context.get("requirement_draft") if isinstance(context.get("requirement_draft"), dict) else {}
        catalog = target_catalog(context)
        return {
            "issue_ids": list(context.get("issue_ids") or []),
            "readonly_issue_ids": list(context.get("other_issue_ids_readonly") or []),
            "requirements": [str(row.get("id")) for row in (draft.get("requirements") or [])
                             if isinstance(row, dict) and row.get("id")],
            "target_catalog": catalog,
        }
    draft = context.get("requirement_draft") if isinstance(context.get("requirement_draft"), dict) else {}
    requirements = [row for row in (draft.get("requirements") or []) if isinstance(row, dict)]
    product = draft.get("product") if isinstance(draft.get("product"), dict) else {}
    req_ids = [str(row.get("id")) for row in requirements if row.get("id")]
    catalog = target_catalog(context)
    targets = [path for path, info in catalog.items()
               if info.get("kind") in {"requirement_field", "product_field", "decision_table",
                                       "decision_field", "assumption_field"}]
    evidence = list(req_ids)
    for claim in context.get("claims") or []:
        if isinstance(claim, dict) and claim.get("id"):
            evidence.append(str(claim["id"]))
    for key in ("decisions", "assumptions", "issues", "revisions"):
        for row in draft.get(key) or []:
            if isinstance(row, dict) and row.get("id"):
                evidence.append(str(row["id"]))
    return {
        "requirements": req_ids + (["product"] if product else []),
        "target_catalog": catalog,
        "target_refs": list(dict.fromkeys(targets)),
        "requirement_refs": req_ids + (["product"] if product else []),
        "evidence_refs": list(dict.fromkeys(evidence)),
        "issue_ids": [str(row["id"]) for row in (draft.get("issues") or [])
                      if isinstance(row, dict) and row.get("id")]
                  + [str(item) for item in (context.get("issue_ids") or [])],
        "revision_ids": [str(row["id"]) for row in (draft.get("revisions") or [])
                         if isinstance(row, dict) and row.get("id")],
    }


def _derive_reference(raw: Any, known: set[str], context: dict[str, Any],
                      path: str) -> tuple[str, dict[str, Any] | None]:
    """把唯一可归属的目标路径派生为需求/产品引用，并返回规范化记录。

    未知或歧义引用直接拒绝，不挂到第一条需求，也不静默删除。
    """
    ref = str(raw or "").strip()
    if ref in known:
        return ref, None
    catalog = ((context.get("allowed_references") or {}).get("target_catalog")
               if isinstance(context.get("allowed_references"), dict) else None)
    if not isinstance(catalog, dict):
        catalog = target_catalog(context)
    info = catalog.get(ref)
    if (isinstance(info, dict)
            and info.get("kind") in {"requirement_field", "product_field", "decision_table"}
            and str(info.get("requirement_id") or "") in known):
        target = str(info["requirement_id"])
        if target != ref:
            return target, {"from": ref, "to": target, "kind": info.get("kind", "target"),
                            "reason": "由合法目标目录唯一确定所属需求"}
        return target, None
    if ref.startswith("product.") and "product" in known:
        field_name = ref.split(".", 1)[1].split(".", 1)[0]
        if field_name in PRODUCT_FIELDS:
            return "product", {"from": ref, "to": "product", "kind": "product_field",
                               "reason": "由 product 字段路径唯一确定所属对象"}
        raise ContractError("UNKNOWN_TARGET_REF",
                            f"引用的目标条目不存在：{ref}", path,
                            expected=sorted(known), actual_type=type(ref).__name__, value=ref)
    if ref.startswith("decision_table.") and "product" in known:
        key = ref.split(".", 1)[1].split(".", 1)[0]
        if key in DECISION_TABLE_KEYS:
            return "product", {"from": ref, "to": "product", "kind": "decision_table",
                               "reason": "决定表字段属于全局产品决定"}
        raise ContractError("UNKNOWN_TARGET_REF",
                            f"引用的目标条目不存在：{ref}", path,
                            expected=sorted(known), actual_type=type(ref).__name__, value=ref)
    match = re.match(r"^(R-\d+)\.([A-Za-z_][A-Za-z0-9_]*)$", ref)
    if match:
        base, field_name = match.group(1), match.group(2)
        if base in known and field_name in REQUIREMENT_FIELDS:
            return base, {"from": ref, "to": base, "kind": "requirement_field",
                          "reason": "由需求字段路径唯一确定所属需求"}
        raise ContractError("UNKNOWN_REQUIREMENT",
                            f"问题引用了不存在的需求 {ref}", path,
                            expected=sorted(known), actual_type=type(ref).__name__, value=ref)
    match = re.match(r"^(R-\d+)$", ref)
    if match:
        base = match.group(1)
        if base in known:
            return base, None
        raise ContractError("UNKNOWN_REQUIREMENT",
                            f"问题引用了不存在的需求 {ref}", path,
                            expected=sorted(known), actual_type=type(ref).__name__, value=ref)
    if ref.startswith(("ASM-", "ISS-", "REV-")):
        raise ContractError("INVALID_REFERENCE_KIND",
                            f"过程证据或主张编号不能当作需求引用：{ref}", path,
                            expected=sorted(known), actual_type=type(ref).__name__, value=ref)
    raise ContractError("UNKNOWN_REQUIREMENT", f"问题引用了不存在的需求 {ref}", path,
                        expected=sorted(known), actual_type=type(ref).__name__, value=ref)


def _validate_ref_list(value: Any, path: str, *, draft: dict[str, Any] | None = None,
                       allowed_bare: set[str] | None = None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ContractError("INVALID_FIELD", "引用列表必须是字符串数组", path,
                            expected="array of strings", actual_type=type(value).__name__,
                            value=value)
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ContractError("INVALID_FIELD", "引用必须是非空字符串", f"{path}[{index}]",
                                expected="non-empty string", actual_type=type(item).__name__,
                                value=item)
        ref = _canonicalize_short_ref(item.strip(), draft)
        if allowed_bare and ref in allowed_bare:
            pass
        elif draft is not None:
            if ref.startswith(("ISS-", "REV-")) or not _draft_path_exists(draft, ref):
                raise ContractError("UNKNOWN_TARGET_REF",
                                    f"引用的目标条目不存在：{ref}", f"{path}[{index}]",
                                    expected="existing requirement/product/decision reference",
                                    actual_type=type(item).__name__, value=ref)
        elif _ref_tokens(ref):
            pass
        if ref not in result:
            result.append(ref)
    return result


def _issue_category(row: dict[str, Any], path: str) -> str:
    declared = str(row.get("category") or "").strip()
    if declared:
        if declared not in ISSUE_CATEGORIES:
            raise ContractError("INVALID_ENUM",
                                f"category 必须是 {'/'.join(ISSUE_CATEGORIES)} 之一",
                                f"{path}.category", expected=list(ISSUE_CATEGORIES),
                                actual_type=type(row.get("category")).__name__,
                                value=declared)
        return declared
    kind = str(row.get("kind") or "").strip().lower()
    field_name = str(row.get("field") or "").strip().lower()
    if kind in {"optional_enhancement", "enhancement"} or field_name == "optional_enhancement":
        return "optional_enhancement"
    if kind in {"implementation_risk", "implementation"} or field_name in {
            "implementation_risk", "implementation"}:
        return "implementation_risk"
    if kind in {"fact_to_verify", "fact"} or field_name in {"fact_to_verify", "fact"}:
        return "fact_to_verify"
    # 未声明类别时仅按结构化字段归属需求缺陷；不读取文本关键词。
    return "requirement_defect"


def normalize_review_output(raw: Any, *, role_id: str, context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "审查输出必须是对象", "review")
    known = set(context.get("requirement_ids") or [])
    known.add("product")
    rows = raw.get("issues")
    if rows is None:
        rows = raw.get("objections") or []
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "issues 必须是数组", "issues")
    issues: list[dict[str, Any]] = []
    draft_for_prepass = context.get("requirement_draft") or {}
    transfer_errors: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        path = f"issues[{index}]"
        rule_status = str(row.get("rule_status") or "").strip()
        kind_value = str(row.get("kind") or "").strip()
        if not (rule_status in {"determined", "implementation"}
                or kind_value in {"test_case", "rule_covered", "behavior_test"}):
            continue
        try:
            rule_refs = _validate_ref_list(
                row.get("rule_refs"), f"{path}.rule_refs",
                draft=draft_for_prepass or None)
            if not rule_refs:
                raise ContractError("RULE_EVIDENCE_REQUIRED",
                                    "转交测试/实现任务必须给出所依据的当前规则引用",
                                    f"{path}.rule_refs", expected="existing rule/decision refs")
        except ContractError as exc:
            transfer_errors.append({
                "code": exc.code, "message": exc.message,
                "field_path": exc.path or f"{path}.rule_refs",
                "expected": exc.expected, "actual_type": exc.actual_type,
                "value": exc.value,
            })
        try:
            _text(row.get("unique_expectation") or row.get("derivation")
                  or row.get("expected_result"), f"{path}.unique_expectation")
        except ContractError as exc:
            transfer_errors.append({
                "code": "RULE_EVIDENCE_REQUIRED",
                "message": exc.message or "转交测试/实现任务必须给出唯一预期",
                "field_path": exc.path or f"{path}.unique_expectation",
                "expected": "unique_expectation", "actual_type": exc.actual_type,
                "value": exc.value,
            })
        raw_pre = row.get("preconditions")
        try:
            if isinstance(raw_pre, str):
                pre_values = [raw_pre.strip()] if raw_pre.strip() else []
            else:
                pre_values = _text_list(raw_pre, f"{path}.preconditions")
            if not pre_values:
                raise ContractError("RULE_EVIDENCE_REQUIRED",
                                    "转交测试/实现任务必须说明适用前提",
                                    f"{path}.preconditions", expected="non-empty preconditions")
        except ContractError as exc:
            transfer_errors.append({
                "code": exc.code, "message": exc.message,
                "field_path": exc.path or f"{path}.preconditions",
                "expected": exc.expected, "actual_type": exc.actual_type,
                "value": exc.value,
            })
        if not str(row.get("verification") or "").strip():
            transfer_errors.append({
                "code": "RULE_EVIDENCE_REQUIRED",
                "message": "转交测试/实现任务必须给出核验方式",
                "field_path": f"{path}.verification",
                "expected": "non-empty verification", "actual_type": "str",
                "value": row.get("verification"),
            })
    issues: list[dict[str, Any]] = []
    normalizations: list[dict[str, Any]] = []
    aggregate: list[dict[str, Any]] = list(transfer_errors)

    def _error_record(exc: ContractError, default_path: str) -> list[dict[str, Any]]:
        nested = getattr(exc, "errors", None)
        if not nested and isinstance(getattr(exc, "detail", None), dict):
            nested = exc.detail.get("errors")
        if nested:
            return [deepcopy(item) for item in nested if isinstance(item, dict)]
        return [{
            "code": exc.code, "message": exc.message,
            "field_path": getattr(exc, "path", None) or default_path,
            "expected": getattr(exc, "expected", None),
            "actual_type": getattr(exc, "actual_type", None),
            "value": getattr(exc, "value", None),
        }]

    for index, row in enumerate(rows):
        path = f"issues[{index}]"
        if not isinstance(row, dict):
            aggregate.append({"code": "INVALID_FIELD", "message": "审查问题必须是对象",
                              "field_path": path, "expected": "object",
                              "actual_type": type(row).__name__, "value": row})
            continue
        row_errors: list[dict[str, Any]] = []
        row_norms: list[dict[str, Any]] = []

        def record(exc: ContractError, default_path: str) -> None:
            row_errors.extend(_error_record(exc, default_path))

        raw_requirement = str(row.get("requirement_id") or row.get("target") or "").strip()
        requirement_id = ""
        if raw_requirement:
            try:
                requirement_id, norm = _derive_reference(
                    raw_requirement, known, context, f"{path}.requirement_id")
                if norm:
                    row_norms.append({"field": "requirement_id", **norm})
            except ContractError as exc:
                record(exc, f"{path}.requirement_id")
        text = ""
        try:
            text = _text(row.get("text"), f"{path}.text")
        except ContractError as exc:
            record(exc, f"{path}.text")
        consequence = ""
        try:
            consequence = _text(row.get("consequence") or row.get("impact"),
                                f"{path}.consequence")
        except ContractError as exc:
            record(exc, f"{path}.consequence")
        suggestion = ""
        try:
            suggestion = (_text(row.get("suggestion") or row.get("fix") or row.get("recommendation"),
                                f"{path}.suggestion", required=False)
                          or f"按问题修订：{text}")
        except ContractError as exc:
            record(exc, f"{path}.suggestion")
        severity = _severity(row.get("severity"), row.get("blocking"))
        field_name = "general"
        try:
            field_name = _text(row.get("field") or "general", f"{path}.field")
        except ContractError as exc:
            record(exc, f"{path}.field")
        rule_status = str(row.get("rule_status") or "").strip()
        if rule_status and rule_status not in {
                "determined", "missing", "contradiction", "implementation"}:
            record(ContractError(
                "INVALID_ENUM",
                "rule_status 只能是 determined/missing/contradiction/implementation",
                f"{path}.rule_status",
                expected=["determined", "missing", "contradiction", "implementation"],
                actual_type=type(rule_status).__name__, value=rule_status),
                f"{path}.rule_status")
        category = "requirement_defect"
        try:
            category = _issue_category(row, path)
        except ContractError as exc:
            record(exc, f"{path}.category")
        if rule_status in {"determined", "implementation"}:
            category = "implementation_risk"
        elif rule_status in {"missing", "contradiction"}:
            category = "requirement_defect"
        if str(row.get("kind") or "").strip() in {"test_case", "rule_covered", "behavior_test"}:
            category = "implementation_risk"
        draft = context.get("requirement_draft") or {}
        canonical_path = _canonical_issue_path(requirement_id, field_name)
        raw_targets = row.get("target_refs")
        target_refs: list[str] = []
        if raw_targets in (None, [], ""):
            if canonical_path and (not draft or _draft_path_exists(draft, canonical_path)):
                target_refs = [canonical_path]
            elif requirement_id:
                target_refs = [requirement_id]
        else:
            try:
                target_refs = _validate_ref_list(
                    raw_targets, f"{path}.target_refs", draft=draft if draft else None)
            except ContractError as exc:
                record(exc, f"{path}.target_refs")
        raw_reqs = row.get("requirement_refs")
        requirement_refs: list[str] = []
        if raw_reqs in (None, [], ""):
            if requirement_id:
                requirement_refs = [requirement_id]
        else:
            raw_list = [raw_reqs] if isinstance(raw_reqs, str) else raw_reqs
            if not isinstance(raw_list, list):
                record(ContractError("INVALID_FIELD", "引用列表必须是字符串数组",
                                     f"{path}.requirement_refs",
                                     expected="array of strings",
                                     actual_type=type(raw_reqs).__name__, value=raw_reqs),
                       f"{path}.requirement_refs")
            else:
                for ref_index, item in enumerate(raw_list):
                    ref_path = f"{path}.requirement_refs[{ref_index}]"
                    if not isinstance(item, str) or not item.strip():
                        record(ContractError("INVALID_FIELD", "引用必须是非空字符串", ref_path,
                                             expected="non-empty string",
                                             actual_type=type(item).__name__, value=item),
                               ref_path)
                        continue
                    try:
                        derived, norm = _derive_reference(item, known, context, ref_path)
                        if derived not in requirement_refs:
                            requirement_refs.append(derived)
                        if norm:
                            row_norms.append({"field": f"requirement_refs[{ref_index}]", **norm})
                    except ContractError as exc:
                        record(exc, ref_path)
        if not raw_requirement and not requirement_id:
            candidates: set[str] = set()
            for item in requirement_refs:
                if item in known:
                    candidates.add(item)
            for item in target_refs:
                try:
                    derived, _norm = _derive_reference(item, known, context, f"{path}.target_refs")
                    if derived in known:
                        candidates.add(derived)
                except ContractError:
                    pass
            if len(candidates) == 1:
                requirement_id = next(iter(candidates))
                row_norms.append({
                    "field": "requirement_id", "from": "target_refs/requirement_refs",
                    "to": requirement_id, "kind": "derived_requirement",
                    "reason": "由唯一合法目标或需求引用派生需求编号",
                })
            else:
                requirement_id = "product"
        if requirement_id and requirement_id not in known:
            record(ContractError("UNKNOWN_REQUIREMENT",
                                 f"问题引用了不存在的需求 {requirement_id}",
                                 f"{path}.requirement_id", expected=sorted(known),
                                 actual_type=type(requirement_id).__name__,
                                 value=requirement_id), f"{path}.requirement_id")
        counterexample = ""
        try:
            counterexample = _text(row.get("counterexample") or row.get("evidence_text"),
                                   f"{path}.counterexample", required=False)
        except ContractError as exc:
            record(exc, f"{path}.counterexample")
        evidence_raw = row.get("evidence_refs")
        if evidence_raw is None and isinstance(row.get("evidence"), list):
            evidence_raw = row.get("evidence")
        evidence_refs: list[str] = []
        try:
            evidence_refs = _text_list(evidence_raw, f"{path}.evidence_refs")
        except ContractError as exc:
            record(exc, f"{path}.evidence_refs")
        if not counterexample and not evidence_refs and not row_errors:
            record(ContractError(
                "EVIDENCE_REQUIRED",
                "新增问题必须给出具体反例或可核对证据（counterexample 或 evidence_refs）",
                f"{path}.counterexample", expected="concrete counterexample or evidence_refs"),
                f"{path}.counterexample")
        evidence_known = set(known)
        for claim in context.get("claims") or []:
            if isinstance(claim, dict) and claim.get("id"):
                evidence_known.add(str(claim["id"]))
        if draft:
            for section in ("decisions", "assumptions", "issues", "revisions"):
                for saved_row in draft.get(section) or []:
                    if isinstance(saved_row, dict) and saved_row.get("id"):
                        evidence_known.add(str(saved_row["id"]))
            evidence_known.update(str(item) for item in (context.get("issue_ids") or []))
        for ref_index, ref in enumerate(evidence_refs):
            if ref in evidence_known or (draft and _draft_path_exists(draft, ref)):
                continue
            record(ContractError("UNKNOWN_EVIDENCE_REF",
                                 f"证据引用不存在：{ref}", f"{path}.evidence_refs[{ref_index}]",
                                 expected="existing claim/requirement/decision ref",
                                 actual_type=type(ref).__name__, value=ref),
                   f"{path}.evidence_refs[{ref_index}]")
        rule_refs: list[str] = []
        unique_expectation = ""
        rule_preconditions: list[str] = []
        kind_value = str(row.get("kind") or "").strip()
        is_transfer = (rule_status in {"determined", "implementation"}
                       or kind_value in {"test_case", "rule_covered", "behavior_test"})
        if is_transfer:
            try:
                if isinstance(row.get("rule_refs"), list):
                    rule_refs = _validate_ref_list(row.get("rule_refs"), f"{path}.rule_refs",
                                                   draft=draft or None)
                else:
                    raise ContractError("RULE_EVIDENCE_REQUIRED",
                                        "转交测试/实现任务必须给出所依据的当前规则引用",
                                        f"{path}.rule_refs", expected="existing rule/decision refs")
                if not rule_refs:
                    raise ContractError("RULE_EVIDENCE_REQUIRED",
                                        "转交测试/实现任务必须给出所依据的当前规则引用",
                                        f"{path}.rule_refs", expected="existing rule/decision refs")
            except ContractError as exc:
                record(exc, f"{path}.rule_refs")
            try:
                unique_expectation = _text(
                    row.get("unique_expectation") or row.get("derivation")
                    or row.get("expected_result"), f"{path}.unique_expectation")
            except ContractError as exc:
                record(exc, f"{path}.unique_expectation")
            try:
                raw_pre = row.get("preconditions")
                if isinstance(raw_pre, str):
                    rule_preconditions = [raw_pre.strip()] if raw_pre.strip() else []
                else:
                    rule_preconditions = _text_list(raw_pre, f"{path}.preconditions")
                if not rule_preconditions:
                    raise ContractError("RULE_EVIDENCE_REQUIRED",
                                        "转交测试/实现任务必须说明适用前提",
                                        f"{path}.preconditions",
                                        expected="non-empty preconditions")
            except ContractError as exc:
                record(exc, f"{path}.preconditions")
            if not str(row.get("verification") or "").strip():
                record(ContractError("RULE_EVIDENCE_REQUIRED",
                                     "转交测试/实现任务必须给出核验方式",
                                     f"{path}.verification",
                                     expected="non-empty verification",
                                     actual_type="str", value=row.get("verification")),
                       f"{path}.verification")
        origin = str(row.get("origin") or "").strip()
        if origin and origin not in {"residual", "reopened", "independent"}:
            record(ContractError("INVALID_ENUM", "origin 只能是 residual/reopened/independent",
                                 f"{path}.origin",
                                 expected=["residual", "reopened", "independent"],
                                 actual_type=type(origin).__name__, value=origin),
                   f"{path}.origin")
        related_issue_id = str(row.get("related_issue_id") or "").strip()
        if related_issue_id and draft and related_issue_id not in {
                str(item.get("id")) for item in (draft.get("issues") or []) if isinstance(item, dict)}:
            record(ContractError("UNKNOWN_ISSUE", f"关联问题不存在：{related_issue_id}",
                                 f"{path}.related_issue_id", value=related_issue_id),
                   f"{path}.related_issue_id")
        if row_errors:
            aggregate.extend(row_errors)
            continue
        blocking = category == "requirement_defect"
        if category in {"optional_enhancement", "implementation_risk"}:
            blocking = False
        issue = {
            "requirement_id": requirement_id,
            "field": field_name,
            "kind": str(row.get("kind") or field_name or "defect"),
            "category": category,
            "text": text,
            "consequence": consequence,
            "suggestion": suggestion,
            "severity": severity,
            "blocking": blocking,
            "counterexample": counterexample,
            "evidence_refs": evidence_refs,
            "target_refs": target_refs,
            "requirement_refs": requirement_refs,
            "origin": str(row.get("origin") or "").strip(),
            "related_issue_id": str(row.get("related_issue_id") or "").strip(),
            "rule_status": rule_status,
            "rule_refs": rule_refs,
            "unique_expectation": unique_expectation,
            "preconditions": rule_preconditions,
            "root_cause_key": str(row.get("root_cause_key") or "").strip(),
            "verification": _text(row.get("verification"), f"{path}.verification",
                                  required=False),
            "environment": _text(row.get("environment"), f"{path}.environment",
                                 required=False),
            "method": _text(row.get("method"), f"{path}.method", required=False),
            "probe_result": _text(row.get("probe_result"), f"{path}.probe_result",
                                  required=False),
            "evidence_location": _text(row.get("evidence_location"),
                                       f"{path}.evidence_location", required=False),
            "scope": _text(row.get("scope"), f"{path}.scope", required=False),
        }
        if row_norms:
            issue["ref_normalizations"] = row_norms
            normalizations.extend({"issue_index": index, **item} for item in row_norms)
        issues.append(issue)
    if aggregate:
        unique: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for item in aggregate:
            key = (str(item.get("field_path") or ""), str(item.get("code") or ""),
                   str(item.get("message") or ""))
            if key in seen:
                continue
            seen.add(key)
            unique.append(item)
        first_error = unique[0]
        summary = "；".join(
            f"{item.get('field_path') or 'issues'}：{item.get('message') or ''}"
            for item in unique[:10])
        prefix = ("转交测试/实现任务协议字段不完整（一次汇总）："
                  if transfer_errors else "审查输出存在协议错误（一次汇总）：")
        aggregated = ContractError(
            first_error.get("code") or "INVALID_FIELD",
            prefix + summary,
            first_error.get("field_path") or "issues",
            expected=first_error.get("expected"),
            actual_type=first_error.get("actual_type"),
            value=first_error.get("value"),
            detail={"errors": unique},
        )
        aggregated.errors = unique
        raise aggregated
    return {"role": role_id, "issues": issues, "ref_normalizations": normalizations}


def _normalize_assumption_updates(rows: Any, path: str) -> list[dict[str, Any]]:
    updates: list[dict[str, Any]] = []
    if rows is None:
        return updates
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "assumption_updates 必须是数组", path)
    for index, row in enumerate(rows):
        row_path = f"{path}[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "假设更新必须是对象", row_path)
        action = str(row.get("action") or "update").strip()
        if action not in {"add", "update", "remove", "supersede"}:
            raise ContractError("INVALID_ENUM", "假设更新 action 必须是 add/update/remove/supersede",
                                f"{row_path}.action")
        item: dict[str, Any] = {"action": action}
        if action in {"update", "remove", "supersede"}:
            item["id"] = _text(row.get("id"), f"{row_path}.id")
        else:
            item["id"] = str(row.get("id") or "").strip()
        if action == "add":
            item["text"] = _text(row.get("text"), f"{row_path}.text")
            item["verify_by"] = _text(row.get("verify_by"), f"{row_path}.verify_by", required=False) or "在实现或验收前验证"
            item["reason"] = str(row.get("reason") or "").strip()
        elif action == "update":
            raw_status = str(row.get("status") or "").strip().lower()
            raw_replaced_by = str(row.get("replaced_by") or row.get("superseded_by") or "").strip()
            raw_text = str(row.get("text") or "").strip() if row.get("text") is not None else ""
            supersede_match = re.search(
                r"(?:已由|已被|由)\s*(BDEC-\d+|[A-Z]+-\d+)[^。\n]{0,24}(?:替代|取代|覆盖|关闭|作废)",
                raw_text,
            )
            text_marks_superseded = bool(
                supersede_match
                or re.search(r"(?:已替代|已作废|已关闭).{0,16}(?:仅作历史记录|不再有效)", raw_text)
            )
            if (raw_status in {"superseded", "closed", "resolved", "removed", "obsolete"}
                    or raw_replaced_by or text_marks_superseded):
                item["action"] = "supersede"
                item["replaced_by"] = raw_replaced_by or (supersede_match.group(1) if supersede_match else "")
                item["reason"] = str(
                    row.get("change_reason") or row.get("justification")
                    or row.get("why") or row.get("reason") or raw_text).strip()
                updates.append(item)
                continue
            # 未修改字段由程序保留；模型只提交需要变更的字段和修改理由。
            changed_field = False
            if "text" in row and row.get("text") is not None:
                item["text"] = _text(row.get("text"), f"{row_path}.text")
                changed_field = True
            if "verify_by" in row and row.get("verify_by") is not None:
                item["verify_by"] = _text(row.get("verify_by"), f"{row_path}.verify_by")
                changed_field = True
            if not changed_field:
                raise ContractError(
                    "INVALID_FIELD", "假设更新至少修改 text 或 verify_by 之一",
                    row_path, expected=["text", "verify_by"])
            change_reason = str(
                row.get("change_reason") or row.get("justification")
                or row.get("why") or row.get("reason") or "").strip()
            if change_reason:
                item["change_reason"] = change_reason
            item["reason"] = change_reason
        else:
            item["replaced_by"] = str(row.get("replaced_by") or row.get("superseded_by") or "").strip()
            item["reason"] = str(row.get("reason") or "").strip()
        updates.append(item)
    return updates


def _normalize_decision_updates(rows: Any, path: str) -> list[dict[str, Any]]:
    updates: list[dict[str, Any]] = []
    if rows is None:
        return updates
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "decision_updates 必须是数组", path)
    for index, row in enumerate(rows):
        row_path = f"{path}[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "决定更新必须是对象", row_path)
        action = str(row.get("action") or "update").strip()
        if action not in {"add", "update", "remove"}:
            raise ContractError("INVALID_ENUM", "决定更新 action 必须是 add/update/remove", f"{row_path}.action")
        item: dict[str, Any] = {"action": action}
        if action in {"update", "remove"}:
            item["id"] = _text(row.get("id"), f"{row_path}.id")
        if action == "add":
            item["scope"] = _text(row.get("scope"), f"{row_path}.scope")
            item["choice"] = _text(row.get("choice"), f"{row_path}.choice")
            item["reason"] = _text(row.get("reason"), f"{row_path}.reason")
            policy = str(row.get("policy") or "default")
            item["policy"] = policy if policy in POLICIES else "default"
            item["decision_key"] = str(row.get("decision_key") or "").strip()
            item["requirement_id"] = str(row.get("requirement_id") or "")
        elif action == "update":
            changed_field = False
            for key in ("scope", "choice", "reason"):
                if key in row and row.get(key) is not None:
                    item[key] = _text(row.get(key), f"{row_path}.{key}")
                    changed_field = True
            if "policy" in row and row.get("policy") not in (None, ""):
                policy = str(row.get("policy"))
                if policy not in POLICIES:
                    raise ContractError("INVALID_ENUM", f"policy 必须是 {'/'.join(POLICIES)} 之一",
                                        f"{row_path}.policy", expected=list(POLICIES), value=policy)
                item["policy"] = policy
                changed_field = True
            for key in ("decision_key", "requirement_id"):
                if key in row and row.get(key) is not None:
                    item[key] = str(row.get(key) or "").strip()
                    changed_field = True
            if not changed_field:
                raise ContractError(
                    "INVALID_FIELD",
                    "决定更新至少修改 scope/choice/reason/policy/decision_key/requirement_id 之一",
                    row_path)
            change_reason = str(
                row.get("change_reason") or row.get("justification")
                or row.get("why") or row.get("reason") or "").strip()
            if change_reason:
                item["change_reason"] = change_reason
        updates.append(item)
    return updates


def normalize_revision_output(raw: Any, *, context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "修订输出必须是对象", "revisions")
    rows = raw.get("revisions")
    if rows is None:
        rows = raw.get("decisions") or []
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "revisions 必须是数组", "revisions")
    issue_ids = set(context.get("issue_ids") or [])
    requirement_ids = set(context.get("requirement_ids") or [])
    issue_lookup: dict[str, dict[str, Any]] = {}
    for item in context.get("issues") or []:
        if isinstance(item, dict) and item.get("id"):
            issue_lookup[str(item["id"])] = item
    draft_payload = context.get("_full_requirement_draft") or context.get("requirement_draft") or {}
    draft_requirements = {
        str(row.get("id")): row for row in (draft_payload.get("requirements") or [])
        if isinstance(row, dict) and row.get("id")
    }
    draft_product = draft_payload.get("product") if isinstance(draft_payload.get("product"), dict) else {}
    draft_decision_table = (draft_payload.get("decision_table")
                            if isinstance(draft_payload.get("decision_table"), dict) else {})
    expected_version = context.get("baseline_version")
    expected_hash = context.get("baseline_hash")
    if raw.get("baseline_version") is not None and expected_version is not None:
        if str(raw.get("baseline_version")) != str(expected_version):
            raise ContractError("STALE_BASELINE", "修订目标基线版本已过期",
                                "baseline_version")
    if raw.get("baseline_hash") and expected_hash and str(raw.get("baseline_hash")) != str(expected_hash):
        raise ContractError("STALE_BASELINE", "修订绑定的基线哈希不匹配", "baseline_hash")
    revisions: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        path = f"revisions[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "修订项必须是对象", path)
        issue_id = _text(row.get("issue_id") or row.get("issue"), f"{path}.issue_id")
        if issue_ids and issue_id not in issue_ids:
            raise ContractError("UNKNOWN_ISSUE", f"引用了不存在的审查问题 {issue_id}", f"{path}.issue_id")
        action = _text(row.get("action") or "accept", f"{path}.action")
        if action not in ACTIONS:
            raise ContractError("INVALID_ENUM", f"action 必须是 {'/'.join(ACTIONS)} 之一", f"{path}.action")
        if row.get("acceptance_review") not in (None, {}) and context.get("coordinator_protocol"):
            raise ContractError(
                "AUTHORIZATION_REQUIRED",
                "协调者只能提交候选或申请复核，不得写入 acceptance_review/verified/reviewer 等独立复核证明",
                f"{path}.acceptance_review")
        requirement_id = str(row.get("requirement_id") or "").strip()
        ref_norms: list[dict[str, Any]] = []
        if requirement_id and requirement_id not in requirement_ids | {"product"}:
            try:
                derived, norm = _derive_reference(
                    requirement_id, requirement_ids | {"product"}, context,
                    f"{path}.requirement_id")
                requirement_id = derived
                if norm:
                    ref_norms.append({"field": "requirement_id", **norm})
            except ContractError:
                pass
        changes = row.get("changes") or {}
        if changes is not None and not isinstance(changes, dict):
            raise ContractError("INVALID_FIELD", "changes 必须是对象", f"{path}.changes")
        changes = dict(changes or {})
        # 来源/身份由程序维护；模型即便在修订里填写 sources 也不能改写来源。
        changes.pop("sources", None)
        raw_requirement_changes = row.get("requirement_changes")
        requirement_changes: dict[str, dict[str, Any]] = {}
        if raw_requirement_changes not in (None, {}):
            if not isinstance(raw_requirement_changes, dict):
                raise ContractError("INVALID_FIELD", "requirement_changes 必须是按需求 ID 分组的对象",
                                    f"{path}.requirement_changes")
            for raw_rid, raw_fields in raw_requirement_changes.items():
                target_rid = str(raw_rid or "").strip()
                if target_rid not in requirement_ids:
                    raise ContractError("UNKNOWN_REQUIREMENT",
                                        f"requirement_changes 引用了不存在的需求 {target_rid}",
                                        f"{path}.requirement_changes.{target_rid}")
                if not isinstance(raw_fields, dict) or not raw_fields:
                    raise ContractError("INVALID_FIELD",
                                        "requirement_changes 每个需求必须给出非空字段对象",
                                        f"{path}.requirement_changes.{target_rid}")
                cleaned_fields: dict[str, Any] = {}
                for key, value in raw_fields.items():
                    if key == "acceptance":
                        raise ContractError(
                            "INVALID_FIELD",
                            "验收修改不能整表写入 requirement_changes；请使用 acceptance_changes "
                            "按稳定验收 ID 更新或 acceptance_mapping",
                            f"{path}.requirement_changes.{target_rid}.acceptance")
                    if key not in REQUIREMENT_FIELDS or key == "sources":
                        raise ContractError(
                            "INVALID_FIELD",
                            f"requirement_changes.{target_rid} 不支持字段 {key}",
                            f"{path}.requirement_changes.{target_rid}.{key}")
                    cleaned_fields[key] = deepcopy(value)
                requirement_changes[target_rid] = cleaned_fields
        product_changes = row.get("product_changes") or {}
        if not isinstance(product_changes, dict):
            raise ContractError("INVALID_FIELD", "product_changes 必须是对象", f"{path}.product_changes")
        product_changes = dict(product_changes)
        bad_product = [key for key in product_changes if key not in PRODUCT_FIELDS]
        if bad_product:
            raise ContractError(
                "INVALID_FIELD",
                f"不支持修改产品字段 {bad_product[0]}；product_changes 只允许 "
                f"{'、'.join(PRODUCT_FIELDS)}；assumption_updates、decision_updates、"
                "decision_table、conditions 必须放在修订项顶层，不能嵌入 product_changes；"
                "修改已有全局决定请使用顶层 decision_updates（action=update，id 填已有决定编号）",
                f"{path}.product_changes.{bad_product[0]}")
        product_changes = dict(product_changes)
        # 模型偶尔会把需求字段挂在 requirement_id=product 的修订下；按问题归属或文本引用的需求编号回填。
        issue_row = issue_lookup.get(issue_id) or {}
        inferred_req = str(issue_row.get("requirement_id") or "").strip()
        if changes and inferred_req and inferred_req != "product" and inferred_req in requirement_ids:
            if requirement_id in {"", "product"} and (
                    requirement_id == "" or any(key not in PRODUCT_FIELDS for key in changes)):
                requirement_id = inferred_req
        if requirement_id == "product" and changes:
            req_part = {key: value for key, value in changes.items() if key in REQUIREMENT_FIELDS}
            prod_part = {key: value for key, value in changes.items() if key in PRODUCT_FIELDS}
            if prod_part:
                product_changes = {**prod_part, **product_changes}
            if req_part:
                target = inferred_req if inferred_req in requirement_ids and inferred_req != "product" else ""
                if target:
                    requirement_id = target
                    changes = req_part
                else:
                    raise ContractError(
                        "INVALID_FIELD",
                        f"product 修订不能包含需求字段 {'、'.join(sorted(req_part))}"
                        f"（issue={issue_id}）；请使用 requirement_changes 按需求 ID 分组，"
                        "或按问题所属需求编号（R-01 等）提交修订；"
                        "product 只能修改产品字段；修改已有全局决定请使用顶层 "
                        "decision_updates（action=update，id 填已有决定编号），"
                        "不能写进 changes.decisions",
                        f"{path}.changes")
            else:
                leftovers = [key for key in changes
                             if key not in REQUIREMENT_FIELDS and key not in PRODUCT_FIELDS]
                if leftovers:
                    raise ContractError(
                        "INVALID_FIELD",
                        f"product 的 changes 不接受字段 {leftovers[0]}（issue={issue_id}）；"
                        "decision_table、decision_updates、assumption_updates 必须放在修订项顶层，"
                        "product 的 changes 只能写产品字段",
                        f"{path}.changes.{leftovers[0]}", value=leftovers[0])
                changes = {}
        allowed_fields = PRODUCT_FIELDS if requirement_id == "product" else REQUIREMENT_FIELDS
        unknown_fields = [key for key in changes if key not in allowed_fields]
        if unknown_fields:
            raise ContractError(
                "INVALID_FIELD",
                f"不支持修改字段 {unknown_fields[0]}（issue={issue_id}, "
                f"requirement_id={requirement_id or '（空）'}；需求字段请填写问题所属需求编号，"
                "只有 requirement_id=product 才能改产品字段）",
                f"{path}.changes.{unknown_fields[0]}")
        if requirement_changes and changes and requirement_id in requirement_changes:
            overlap = set(changes) & set(requirement_changes[requirement_id])
            if overlap:
                raise ContractError(
                    "INVALID_FIELD",
                    f"requirement_changes.{requirement_id} 与 changes 重复字段 {'、'.join(sorted(overlap))}",
                    f"{path}.requirement_changes.{requirement_id}")
            requirement_changes[requirement_id] = {
                **requirement_changes[requirement_id], **changes}
            changes = {}
        # 模型常把整条需求复制进每个修订项；去掉与当前基线相同的字段，避免重复覆盖与伪冲突。
        if changes and requirement_id != "product":
            base_req = draft_requirements.get(requirement_id) or {}
            filtered: dict[str, Any] = {}
            for key, value in changes.items():
                normalized_value = _normalize_change_value(key, value)
                if key in base_req and base_req.get(key) == normalized_value:
                    continue
                filtered[key] = value
            changes = filtered
        if requirement_changes:
            for target_rid, fields_map in list(requirement_changes.items()):
                base_req = draft_requirements.get(target_rid) or {}
                filtered_req = {
                    key: value for key, value in fields_map.items()
                    if not (key in base_req and base_req.get(key) == _normalize_change_value(key, value))
                }
                if filtered_req:
                    requirement_changes[target_rid] = filtered_req
                else:
                    requirement_changes.pop(target_rid, None)
        if product_changes and draft_product:
            cleaned_product: dict[str, Any] = {}
            for key, value in product_changes.items():
                if key == "goal":
                    if _text(value, "product_changes.goal") == str(draft_product.get("goal") or ""):
                        continue
                elif key in {"target_users", "scenarios", "platform", "launch_conditions"}:
                    if _text_list(value, f"product_changes.{key}") == list(draft_product.get(key) or []):
                        continue
                elif key == "non_goals" and not value:
                    continue
                cleaned_product[key] = value
            product_changes = cleaned_product
        new_requirement = row.get("new_requirement")
        if new_requirement is not None:
            if not isinstance(new_requirement, dict):
                raise ContractError("INVALID_FIELD", "new_requirement 必须是对象", f"{path}.new_requirement")
            new_requirement = normalize_requirement(new_requirement, req_id="", index=index)
            new_requirement.pop("id", None)
            new_requirement["sources"] = ["coordinator"]
        if action == "accept" and (requirement_id or new_requirement):
            if requirement_id and requirement_id != "product" and requirement_id not in requirement_ids:
                raise ContractError("UNKNOWN_REQUIREMENT",
                                    f"修订引用了不存在的需求 {requirement_id}",
                                    f"{path}.requirement_id")
        policy = str(row.get("policy") or "default")
        if policy not in POLICIES:
            policy = "default"
        conditions = []
        for c_index, condition in enumerate(row.get("conditions") or []):
            if isinstance(condition, str):
                conditions.append({"text": condition, "required": True, "status": "open"})
            elif isinstance(condition, dict):
                conditions.append({
                    "text": _text(condition.get("text"), f"{path}.conditions[{c_index}].text"),
                    "required": bool(condition.get("required", True)),
                    "status": condition.get("status") if condition.get("status") in {"open", "satisfied", "dropped"} else "open",
                })
        acceptance_requirement_id = str(row.get("acceptance_requirement_id") or "").strip()
        if acceptance_requirement_id and (
                acceptance_requirement_id == "product"
                or acceptance_requirement_id not in requirement_ids):
            raise ContractError(
                "UNKNOWN_REQUIREMENT",
                f"acceptance_requirement_id 引用了不存在的需求 {acceptance_requirement_id}",
                f"{path}.acceptance_requirement_id")
        raw_acceptance_changes = row.get("acceptance_changes")
        target_acceptance_rids: list[str] = []
        for ref in issue_row.get("target_refs") or []:
            ref_text = str(ref or "").strip()
            if ref_text.endswith(".acceptance"):
                ref_rid = ref_text.split(".", 1)[0]
                if ref_rid in requirement_ids and ref_rid not in target_acceptance_rids:
                    target_acceptance_rids.append(ref_rid)
        fallback_acceptance_rid = (
            target_acceptance_rids[0] if len(target_acceptance_rids) == 1 else "")
        acceptance_groups: list[tuple[str, Any, str]] = []
        if isinstance(raw_acceptance_changes, dict):
            if raw_acceptance_changes:
                for raw_rid, ops in raw_acceptance_changes.items():
                    target_rid = str(raw_rid or "").strip()
                    if target_rid == "product" or target_rid not in requirement_ids:
                        raise ContractError(
                            "UNKNOWN_REQUIREMENT",
                            f"acceptance_changes 引用了不存在的需求 {target_rid}",
                            f"{path}.acceptance_changes.{target_rid}")
                    acceptance_groups.append((
                        target_rid, ops, f"{path}.acceptance_changes.{target_rid}"))
        elif raw_acceptance_changes not in (None, []):
            if not isinstance(raw_acceptance_changes, list):
                raise ContractError(
                    "INVALID_FIELD",
                    "acceptance_changes 必须是数组或按需求 ID 分组的对象",
                    f"{path}.acceptance_changes")
            grouped_ops: dict[str, list[Any]] = {}
            for op_index, op in enumerate(raw_acceptance_changes):
                op_path = f"{path}.acceptance_changes[{op_index}]"
                if not isinstance(op, dict):
                    raise ContractError("INVALID_FIELD", "验收变更项必须是对象", op_path)
                op_rid = str(op.get("requirement_id") or "").strip()
                if not op_rid:
                    op_rid = acceptance_requirement_id or (
                        requirement_id if requirement_id not in {"", "product"} else "")
                if not op_rid:
                    op_rid = fallback_acceptance_rid
                if not op_rid:
                    raise ContractError(
                        "INVALID_FIELD",
                        "acceptance_changes 必须显式绑定验收所属需求："
                        "填写 acceptance_requirement_id 或在验收项中填写 requirement_id，"
                        "不能用空的 requirement_id 猜测验收所属对象",
                        f"{op_path}.requirement_id",
                        expected=sorted(requirement_ids))
                if op_rid == "product" or op_rid not in requirement_ids:
                    raise ContractError(
                        "UNKNOWN_REQUIREMENT",
                        f"验收修改引用了不存在的需求 {op_rid}",
                        f"{op_path}.requirement_id")
                grouped_ops.setdefault(op_rid, []).append(op)
            if len(grouped_ops) == 1:
                only_rid = next(iter(grouped_ops))
                acceptance_groups.append((
                    only_rid, grouped_ops[only_rid], f"{path}.acceptance_changes"))
            else:
                for target_rid, ops in grouped_ops.items():
                    acceptance_groups.append((
                        target_rid, ops, f"{path}.acceptance_changes[{target_rid}]"))
        acceptance_changes: list[dict[str, Any]] = []
        acceptance_owners: list[str] = []
        for target_rid, ops, ops_path in acceptance_groups:
            target_req = draft_requirements.get(target_rid)
            if target_req is None and isinstance(context.get("acceptance_catalog"), dict):
                catalog_rows = context["acceptance_catalog"].get(target_rid)
                if isinstance(catalog_rows, list):
                    target_req = {
                        "id": target_rid,
                        "acceptance": [str(item.get("text") or "")
                                       for item in catalog_rows if isinstance(item, dict)],
                        "acceptance_ids": [str(item.get("id") or "")
                                           for item in catalog_rows if isinstance(item, dict)],
                    }
            if target_req is None:
                raise ContractError(
                    "UNKNOWN_ACCEPTANCE_TARGET",
                    f"无法取得需求 {target_rid} 的验收目录，不能猜测验收所属对象",
                    ops_path)
            normalized_ops = _normalize_acceptance_ops(ops, ops_path, target_req)
            for op in normalized_ops:
                op["requirement_id"] = target_rid
                acceptance_changes.append(op)
            if target_rid not in acceptance_owners:
                acceptance_owners.append(target_rid)
        normalized_acceptance_requirement_id = (
            acceptance_owners[0] if len(acceptance_owners) == 1 else "")
        acceptance_review = {}
        raw_review = row.get("acceptance_review")
        if raw_review not in (None, {}):
            if not isinstance(raw_review, dict):
                raise ContractError("INVALID_FIELD", "acceptance_review 必须是对象",
                                    f"{path}.acceptance_review")
            reviewer = str(raw_review.get("reviewer") or "").strip()
            if raw_review.get("verified") is not True or reviewer not in REQUIRED_REVIEW_ROLES:
                raise ContractError("INVALID_ACCEPTANCE_REVIEW",
                                    "验收变更复核必须由有效审查角色确认 verified=true",
                                    f"{path}.acceptance_review", expected=list(REQUIRED_REVIEW_ROLES),
                                    value=raw_review)
            if expected_version is not None and raw_review.get("baseline_version") is not None                     and str(raw_review.get("baseline_version")) != str(expected_version):
                raise ContractError("STALE_BASELINE", "验收复核绑定的基线版本已过期",
                                    f"{path}.acceptance_review.baseline_version")
            if expected_hash and raw_review.get("baseline_hash")                     and str(raw_review.get("baseline_hash")) != str(expected_hash):
                raise ContractError("STALE_BASELINE", "验收复核绑定的基线哈希不匹配",
                                    f"{path}.acceptance_review.baseline_hash")
            acceptance_review = {
                "verified": True, "reviewer": reviewer,
                "note": _text(raw_review.get("note"), f"{path}.acceptance_review.note",
                              required=False),
                "baseline_version": raw_review.get("baseline_version"),
                "baseline_hash": str(raw_review.get("baseline_hash") or ""),
            }
        acceptance_mapping = []
        for c_index, item in enumerate(row.get("acceptance_mapping") or []):
            map_path = f"{path}.acceptance_mapping[{c_index}]"
            if not isinstance(item, dict):
                raise ContractError("INVALID_FIELD", "acceptance_mapping 每项必须是对象",
                                    map_path, expected="object")
            source_value = (item.get("from") if item.get("from") is not None
                            else item.get("from_id") if item.get("from_id") is not None
                            else item.get("old") if item.get("old") is not None
                            else item.get("source"))
            target_value = (item.get("to") if item.get("to") is not None
                            else item.get("to_text") if item.get("to_text") is not None
                            else item.get("new") if item.get("new") is not None
                            else item.get("replacement"))
            if not str(source_value or "").strip() or not str(target_value or "").strip():
                raise ContractError("INVALID_FIELD",
                                    "acceptance_mapping 每项需要 from 与 to",
                                    map_path, expected={"from": "string", "to": "string"})
            acceptance_mapping.append({
                "from": _text(source_value, f"{map_path}.from"),
                "to": _text(target_value, f"{map_path}.to"),
                "reason": _text(item.get("reason"), f"{map_path}.reason",
                                required=True),
            })
        decision_table = row.get("decision_table") or {}
        if not isinstance(decision_table, dict):
            raise ContractError("INVALID_FIELD", "decision_table 必须是对象", f"{path}.decision_table")
        decision_table = {
            str(key).strip(): (
                _pending_facts_text(value, f"{path}.decision_table.{key}")
                if str(key).strip() == "pending_facts"
                else _text(value, f"{path}.decision_table.{key}")
            )
            for key, value in decision_table.items()
            if str(key).strip()
            and str(draft_decision_table.get(str(key).strip()) or "") != str(
                _pending_facts_text(value, f"{path}.decision_table.{key}")
                if str(key).strip() == "pending_facts"
                else _text(value, f"{path}.decision_table.{key}"))
        }
        reason_text = _text(row.get("reason"), f"{path}.reason")
        draft_for_refs = draft_payload if isinstance(draft_payload, dict) and draft_payload else None
        raw_target_refs = row.get("target_refs")
        if raw_target_refs in (None, [], ""):
            fallback_targets = list(issue_row.get("target_refs") or [])
            if not fallback_targets and issue_row.get("target_path"):
                fallback_targets = [str(issue_row.get("target_path"))]
            raw_target_refs = fallback_targets
        target_refs = _validate_ref_list(raw_target_refs, f"{path}.target_refs",
                                         draft=draft_for_refs)
        raw_requirement_refs = row.get("requirement_refs")
        if raw_requirement_refs in (None, [], ""):
            fallback_requirements = list(issue_row.get("requirement_refs") or [])
            if not fallback_requirements and requirement_id:
                fallback_requirements = [requirement_id]
            raw_requirement_refs = fallback_requirements
        raw_ref_list = ([raw_requirement_refs] if isinstance(raw_requirement_refs, str)
                        else raw_requirement_refs)
        derived_refs: list[str] = []
        if raw_ref_list is not None:
            if not isinstance(raw_ref_list, list):
                raise ContractError("INVALID_FIELD", "引用列表必须是字符串数组",
                                    f"{path}.requirement_refs",
                                    expected="array of strings",
                                    actual_type=type(raw_requirement_refs).__name__,
                                    value=raw_requirement_refs)
            for ref_index, item in enumerate(raw_ref_list):
                ref_path = f"{path}.requirement_refs[{ref_index}]"
                if not isinstance(item, str) or not item.strip():
                    raise ContractError("INVALID_FIELD", "引用必须是非空字符串", ref_path,
                                        expected="non-empty string",
                                        actual_type=type(item).__name__, value=item)
                derived, norm = _derive_reference(
                    item, requirement_ids | {"product"}, context, ref_path)
                if derived not in derived_refs:
                    derived_refs.append(derived)
                if norm:
                    ref_norms.append({"field": f"requirement_refs[{ref_index}]", **norm})
        requirement_refs = derived_refs
        for ref in requirement_refs:
            if ref not in requirement_ids and ref != "product":
                code = "INVALID_REFERENCE_KIND" if ref.startswith(("ASM-", "ISS-", "REV-")) else "UNKNOWN_REQUIREMENT"
                raise ContractError(code,
                                    f"requirement_refs 只能引用用户需求编号，不能引用 {ref}",
                                    f"{path}.requirement_refs",
                                    expected=sorted(requirement_ids | {"product"}), value=ref)
        unchanged_refs: list[dict[str, str]] = []
        raw_unchanged = row.get("unchanged_refs") or []
        if not isinstance(raw_unchanged, list):
            raise ContractError("INVALID_FIELD", "unchanged_refs 必须是数组",
                                f"{path}.unchanged_refs", expected="array",
                                actual_type=type(raw_unchanged).__name__, value=raw_unchanged)
        for index, item in enumerate(raw_unchanged):
            item_path = f"{path}.unchanged_refs[{index}]"
            if isinstance(item, str):
                ref_value, item_reason = item.strip(), "协调者声明仍与原结论一致"
            elif isinstance(item, dict):
                ref_value = str(item.get("ref") or "").strip()
                item_reason = str(item.get("reason") or "").strip()
            else:
                raise ContractError("INVALID_FIELD", "unchanged_refs 项必须是对象或引用字符串",
                                    item_path)
            if not ref_value or not item_reason:
                raise ContractError("INVALID_FIELD", "unchanged_refs 必须包含 ref 与一致依据理由",
                                    item_path, expected="ref and reason")
            validated = _validate_ref_list([ref_value], item_path, draft=draft_for_refs)
            unchanged_refs.append({"ref": validated[0], "reason": item_reason})
        revisions.append({
            "issue_id": issue_id, "action": action, "requirement_id": requirement_id,
            "changes": changes, "new_requirement": new_requirement,
            "requirement_changes": requirement_changes,
            "product_changes": product_changes,
            "assumption_updates": _normalize_assumption_updates(
                row.get("assumption_updates"), f"{path}.assumption_updates"),
            "decision_updates": _normalize_decision_updates(
                row.get("decision_updates"), f"{path}.decision_updates"),
            "decision_table": decision_table,
            "acceptance_requirement_id": normalized_acceptance_requirement_id,
            "acceptance_changes": acceptance_changes,
            "acceptance_mapping": acceptance_mapping,
            "acceptance_review": acceptance_review,
            "conditions": conditions,
            "target_refs": target_refs,
            "requirement_refs": requirement_refs,
            "unchanged_refs": unchanged_refs,
            "proposed_resolution": _text(
                row.get("proposed_resolution") or reason_text,
                f"{path}.proposed_resolution"),
            "verification": _text(row.get("verification"), f"{path}.verification",
                                  required=False),
            "reason": reason_text,
            "policy": policy,
            **({"ref_normalizations": ref_norms} if ref_norms else {}),
        })
    missing = sorted(issue_ids - {row["issue_id"] for row in revisions})
    if issue_ids and missing:
        raise ContractError("INCOMPLETE_REVISION",
                            "修订未处理全部给定问题：" + "、".join(missing), "revisions")
    return {"revisions": revisions}


def normalize_revision_output_partial(raw: Any, *, context: dict[str, Any]) -> dict[str, Any]:
    """按问题保留合法候选；缺项或单行错误只返回缺失项供定向补齐。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("revisions"), list):
        normalize_revision_output(raw, context=context)
        return {"revisions": [], "accepted_issue_ids": [],
                "missing_issue_ids": [str(item) for item in (context.get("issue_ids") or [])],
                "row_errors": []}
    requested = [str(item) for item in (context.get("issue_ids") or []) if str(item)]
    valid: list[dict[str, Any]] = []
    row_errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(raw.get("revisions") or []):
        if not isinstance(row, dict):
            row_errors.append({"issue_id": "", "index": index, "code": "INVALID_FIELD",
                               "message": "修订项必须是对象", "field_path": f"revisions[{index}]"})
            continue
        issue_id = str(row.get("issue_id") or row.get("issue") or "").strip()
        if requested and issue_id not in requested:
            row_errors.append({"issue_id": issue_id, "index": index, "code": "UNKNOWN_ISSUE",
                               "message": f"引用了不存在的审查问题 {issue_id}",
                               "field_path": f"revisions[{index}].issue_id"})
            continue
        if issue_id and issue_id in seen:
            row_errors.append({"issue_id": issue_id, "index": index, "code": "DUPLICATE_ISSUE",
                               "message": f"同一问题重复返回：{issue_id}",
                               "field_path": f"revisions[{index}].issue_id"})
            continue
        sub_context = deepcopy(context)
        sub_context["issue_ids"] = [issue_id] if issue_id else requested
        payload: dict[str, Any] = {"revisions": [deepcopy(row)]}
        for key in ("baseline_version", "baseline_hash"):
            if raw.get(key) is not None:
                payload[key] = raw.get(key)
        try:
            normalized = normalize_revision_output(payload, context=sub_context)["revisions"]
        except ContractError as error:
            detail = error.payload() if hasattr(error, "payload") else {}
            row_errors.append({
                "issue_id": issue_id, "index": index, "code": error.code,
                "message": error.message,
                "field_path": error.path or detail.get("field_path") or f"revisions[{index}]",
            })
            continue
        if not normalized:
            continue
        valid_row = normalized[0]
        valid.append(valid_row)
        normalized_issue = str(valid_row.get("issue_id") or issue_id)
        if normalized_issue:
            seen.add(normalized_issue)
    missing = [item for item in requested if item not in seen]
    return {
        "revisions": valid,
        "accepted_issue_ids": sorted(seen),
        "missing_issue_ids": missing,
        "row_errors": row_errors,
    }


def revision_candidate_signature(baseline: "Baseline", issue: dict[str, Any],
                                 revision: dict[str, Any]) -> dict[str, Any]:
    refs: list[str] = []
    for ref in [*(issue.get("target_refs") or []), *(revision.get("target_refs") or []),
                issue.get("target_path")]:
        text = str(ref or "").strip()
        if text and text not in refs:
            refs.append(text)
    rid = str(issue.get("requirement_id") or revision.get("requirement_id") or "")
    field_name = str(issue.get("field") or "")
    if rid and rid != "product" and field_name in REQUIREMENT_FIELDS:
        ref = f"{rid}.{field_name}"
        if ref not in refs:
            refs.append(ref)
    signature: dict[str, Any] = {}
    for ref in refs:
        try:
            signature[ref] = baseline.target_current_value(ref)
        except Exception:  # noqa: BLE001
            signature[ref] = None
    return signature


def store_issue_revision_candidate(baseline: "Baseline", issue: dict[str, Any],
                                   revision: dict[str, Any]) -> None:
    issue_id = str(issue.get("id") or revision.get("issue_id") or "")
    if not issue_id:
        return
    cache = baseline.budget.setdefault("issue_revision_candidates", {})
    cache[issue_id] = {
        "issue_id": issue_id,
        "source_version": baseline.version,
        "source_hash": baseline.hash,
        "targets": revision_candidate_signature(baseline, issue, revision),
        "revision": deepcopy(revision),
        "saved_at": now_iso(),
    }


def reusable_issue_revision_candidate(baseline: "Baseline", issue: dict[str, Any]
                                      ) -> dict[str, Any] | None:
    issue_id = str(issue.get("id") or "")
    cache = baseline.budget.get("issue_revision_candidates")
    if not issue_id or not isinstance(cache, dict):
        return None
    record = cache.get(issue_id)
    if not isinstance(record, dict):
        return None
    revision = record.get("revision")
    if not isinstance(revision, dict):
        return None
    if (int(record.get("source_version") or 0) != baseline.version
            or str(record.get("source_hash") or "") != baseline.hash):
        return None
    if record.get("targets") != revision_candidate_signature(baseline, issue, revision):
        return None
    return deepcopy(revision)


def discard_issue_revision_candidates(baseline: "Baseline", issue_ids: list[str]) -> None:
    cache = baseline.budget.get("issue_revision_candidates")
    if not isinstance(cache, dict):
        return
    for issue_id in issue_ids:
        cache.pop(str(issue_id), None)


def normalize_constraint_review_output(raw: Any, *, role_id: str,
                                       context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "约束复核输出必须是对象", "constraint_checks")
    rows = raw.get("constraint_checks")
    if rows is None:
        rows = raw.get("checks")
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "constraint_checks 必须是数组", "constraint_checks")
    candidate_rows = [row for row in context.get("constraint_candidates") or []
                      if isinstance(row, dict) and row.get("id")]
    known = {str(row.get("id")) for row in candidate_rows}
    kinds = {str(row.get("id")): str(row.get("kind") or "constraint")
             for row in candidate_rows}
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        path = f"constraint_checks[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "候选复核项必须是对象", path)
        candidate_id = str(row.get("candidate_id") or row.get("id") or "").strip()
        if not candidate_id or (known and candidate_id not in known):
            raise ContractError("UNKNOWN_CANDIDATE",
                                f"候选复核项引用了不存在的候选：{candidate_id!r}", path)
        if candidate_id in seen:
            raise ContractError("DUPLICATE_CANDIDATE", f"候选 {candidate_id} 重复返回", path)
        seen.add(candidate_id)
        verdict = str(row.get("verdict") or "").strip().lower()
        if kinds.get(candidate_id) == "behavior":
            if verdict == "consistent":
                verdict = "compatible"
            elif verdict == "uncertain":
                verdict = "insufficient"
            allowed = {"compatible", "conflict", "insufficient"}
            if verdict not in allowed:
                raise ContractError("INVALID_ENUM",
                                    f"verdict 必须是 compatible/conflict/insufficient，实际 {verdict!r}",
                                    f"{path}.verdict",
                                    expected=sorted(allowed), actual_type=type(row.get("verdict")).__name__,
                                    value=row.get("verdict"))
            parsed: dict[str, bool] = {}
            for field in ("same_condition", "same_action"):
                raw_value = row.get(field)
                if isinstance(raw_value, str):
                    lowered = raw_value.strip().lower()
                    if lowered in {"true", "yes", "same", "是"}:
                        raw_value = True
                    elif lowered in {"false", "no", "different", "否"}:
                        raw_value = False
                if not isinstance(raw_value, bool):
                    raise ContractError("INVALID_FIELD", f"{field} 必须是布尔值（是/否）",
                                        f"{path}.{field}", expected="boolean",
                                        actual_type=type(row.get(field)).__name__,
                                        value=row.get(field))
                parsed[field] = raw_value
        else:
            parsed = {}
            if verdict not in {"consistent", "conflict", "uncertain"}:
                raise ContractError("INVALID_ENUM",
                                    f"verdict 必须是 consistent/conflict/uncertain，实际 {verdict!r}",
                                    f"{path}.verdict",
                                    expected=["consistent", "conflict", "uncertain"],
                                    actual_type=type(row.get("verdict")).__name__,
                                    value=row.get("verdict"))
        evidence = _text(row.get("evidence") or row.get("note"), f"{path}.evidence")
        suggestion = _text(row.get("suggestion") or row.get("suggested_revision"),
                           f"{path}.suggestion", required=False)
        suggested_target = _text(row.get("suggested_target") or row.get("target"),
                                 f"{path}.suggested_target", required=False)
        check_row = {"candidate_id": candidate_id, "verdict": verdict,
                     "evidence": evidence, "suggestion": suggestion,
                     "suggested_target": suggested_target}
        check_row.update(parsed)
        checks.append(check_row)
    return {"role": role_id, "checks": checks}


def normalize_diagnosis_output(raw: Any, *, role_id: str,
                               context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "根因诊断输出必须是对象", "diagnosis")
    issue_id = _text(raw.get("issue_id"), "diagnosis.issue_id")
    known = {str(row.get("id")) for row in context.get("diagnosis_issues") or []
             if isinstance(row, dict) and row.get("id")}
    if not known and context.get("issue_ids"):
        known = {str(item) for item in context.get("issue_ids") or []}
    if known and issue_id not in known:
        raise ContractError("UNKNOWN_ISSUE", f"诊断引用了不存在的问题 {issue_id}",
                            "diagnosis.issue_id", expected=sorted(known),
                            actual_type=type(issue_id).__name__, value=issue_id)
    handling = _text(raw.get("handling"), "diagnosis.handling").lower()
    allowed = {"coordinator_default", "internal_error", "patch_ineffective",
               "checker_false_positive", "user_conflict", "external_info"}
    if handling not in allowed:
        raise ContractError("INVALID_ENUM", f"handling 必须是 {'/'.join(sorted(allowed))} 之一",
                            "diagnosis.handling", expected=sorted(allowed),
                            actual_type=type(raw.get("handling")).__name__,
                            value=raw.get("handling"))
    return {
        "role": role_id,
        "issue_id": issue_id,
        "handling": handling,
        "root_cause": _text(raw.get("root_cause") or raw.get("reason"), "diagnosis.root_cause"),
        "evidence": _text(raw.get("evidence") or raw.get("note"), "diagnosis.evidence"),
        "next_action": _text(raw.get("next_action") or raw.get("suggestion"),
                             "diagnosis.next_action", required=False),
        "suggested_change": _text(raw.get("suggested_change"),
                                  "diagnosis.suggested_change", required=False),
    }


def normalize_verify_output(raw: Any, *, role_id: str, context: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "复核输出必须是对象", "verify")
    rows = raw.get("checks")
    if rows is None and "issue_id" in raw:
        rows = [raw]
    if not isinstance(rows, list):
        raise ContractError("INVALID_FIELD", "checks 必须是数组", "checks")
    known = {str(item) for item in (context.get("issue_ids") or []) if str(item)}
    if not known:
        raise ContractError("UNKNOWN_ISSUE", "复核上下文没有分配 issue_ids，禁止返回任意问题",
                            "issue_ids", expected="assigned issue_ids")
    for key in ("baseline_version", "baseline_hash"):
        expected = context.get(key)
        if expected is not None and raw.get(key) is not None and str(raw.get(key)) != str(expected):
            raise ContractError("STALE_BASELINE", f"复核输出绑定的 {key} 与当前版本不一致", key,
                                expected=expected, value=raw.get(key))
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    pre_errors: list[dict[str, Any]] = []
    pre_seen: set[str] = set()
    for index, row in enumerate(rows):
        path = f"checks[{index}]"
        if not isinstance(row, dict):
            pre_errors.append({"code": "INVALID_FIELD", "message": "复核项必须是对象",
                               "field_path": path})
            continue
        issue_id = str(row.get("issue_id") or row.get("issue") or "").strip()
        if not issue_id:
            pre_errors.append({"code": "INVALID_FIELD", "message": "复核项缺少 issue_id",
                               "field_path": f"{path}.issue_id"})
        elif issue_id not in known:
            pre_errors.append({"code": "UNKNOWN_ISSUE",
                               "message": f"复核只能返回本批分配的 issue_id，收到 {issue_id}",
                               "field_path": f"{path}.issue_id", "expected": sorted(known),
                               "value": issue_id})
        elif issue_id in pre_seen:
            pre_errors.append({"code": "DUPLICATE_ISSUE",
                               "message": f"同一 issue_id 重复返回：{issue_id}",
                               "field_path": f"{path}.issue_id"})
        if issue_id:
            pre_seen.add(issue_id)
        verified = row.get("verified")
        if not isinstance(verified, bool):
            pre_errors.append({"code": "INVALID_FIELD", "message": "verified 必须是布尔值",
                               "field_path": f"{path}.verified", "expected": "boolean",
                               "actual_type": type(verified).__name__, "value": verified})
        elif verified is False and not str(row.get("note") or "").strip():
            pre_errors.append({"code": "INVALID_FIELD",
                               "message": "verified=false 必须给出具体未解决理由",
                               "field_path": f"{path}.note", "expected": "concrete reason"})
    missing_pre = sorted(known - pre_seen)
    if missing_pre:
        pre_errors.append({"code": "INCOMPLETE_VERIFY_OUTPUT",
                           "message": "复核未返回本批全部 issue_id：" + "、".join(missing_pre),
                           "field_path": "checks", "expected": sorted(known),
                           "value": missing_pre})
    if pre_errors:
        first_error = pre_errors[0]
        summary = "；".join(f"{item['field_path']}：{item['message']}" for item in pre_errors)
        aggregated = ContractError(
            first_error["code"], "复核输出存在协议错误（一次汇总）：" + summary,
            first_error["field_path"], expected=first_error.get("expected"),
            actual_type=first_error.get("actual_type"), value=first_error.get("value"),
            detail={"errors": pre_errors})
        aggregated.errors = pre_errors
        raise aggregated
    for index, row in enumerate(rows):
        path = f"checks[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "复核项必须是对象", path)
        issue_id = _text(row.get("issue_id") or row.get("issue"), f"{path}.issue_id")
        if issue_id not in known:
            raise ContractError("UNKNOWN_ISSUE", f"复核只能返回本批分配的 issue_id，收到 {issue_id}",
                                f"{path}.issue_id", expected=sorted(known), value=issue_id)
        if issue_id in seen:
            raise ContractError("DUPLICATE_ISSUE", f"同一 issue_id 重复返回：{issue_id}",
                                f"{path}.issue_id")
        seen.add(issue_id)
        verified = row.get("verified")
        if not isinstance(verified, bool):
            raise ContractError("INVALID_FIELD", "verified 必须是布尔值", f"{path}.verified",
                                expected="boolean", actual_type=type(verified).__name__, value=verified)
        note = _text(row.get("note"), f"{path}.note", required=False)
        if verified is False and not note.strip():
            raise ContractError("INVALID_FIELD", "verified=false 必须给出具体未解决理由",
                                f"{path}.note", expected="concrete reason", value=note)
        checks.append({"issue_id": issue_id, "verified": verified, "note": note})
    missing = sorted(known - seen)
    if missing:
        raise ContractError("INCOMPLETE_VERIFY_OUTPUT",
                            "复核未返回本批全部 issue_id：" + "、".join(missing),
                            "checks", expected=sorted(known), value=missing)
    return {"role": role_id, "checks": checks}


def _acceptance_change_authorized(row: dict[str, Any] | None,
                                  issue: dict[str, Any] | None) -> bool:
    if not isinstance(issue, dict):
        return False
    if str(issue.get("kind") or "") == "change_request" or issue.get("human_authorized"):
        return True
    if str(issue.get("source") or "") in {"change_request", "human_confirmed"}:
        return True
    if (str(issue.get("rule_status") or "") == "contradiction"
            or str(issue.get("kind") or "") == "behavior_conflict"):
        return True
    return False


def _acceptance_coverage_problem(before: list[str], after: list[str],
                                 row: dict[str, Any] | None = None, *,
                                 before_ids: list[str] | None = None,
                                 after_ids: list[str] | None = None,
                                 issue: dict[str, Any] | None = None,
                                 constraints: list[str] | None = None,
                                 requirement_id: str = "") -> dict[str, Any] | None:
    """结构/引用检查：稳定 ID 改写的语义变化进入定向复核，无依据删除才直接阻断。"""
    if not before or before == after:
        return None
    before_list = [str(item) for item in before]
    after_list = [str(item) for item in after]
    extra = row or {}
    before_ids = list(before_ids or [])
    after_ids = list(after_ids or [])
    reviewed = extra.get("acceptance_review")
    approved = (isinstance(reviewed, dict) and reviewed.get("verified") is True
                and str(reviewed.get("reviewer") or "") in REQUIRED_REVIEW_ROLES)
    if approved:
        return None
    authorized = _acceptance_change_authorized(extra, issue)
    controlled_refs: dict[str, dict[str, str]] = {}

    def add_control(ref: Any, action: str, reason: Any, target: Any = "") -> None:
        clean_ref = str(ref or "").strip()
        clean_reason = str(reason or "").strip()
        if clean_ref and clean_reason:
            controlled_refs[clean_ref] = {
                "action": action, "reason": clean_reason,
                "text": str(target or "").strip(),
            }

    for item in extra.get("acceptance_changes") or []:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "update").strip().lower()
        if action == "delete":
            action = "remove"
        ref = str(item.get("id") or item.get("old_text") or item.get("from") or "").strip()
        target = str(item.get("text") or item.get("new_text") or
                     item.get("to") or "").strip()
        add_control(ref, action, item.get("reason") or item.get("purpose"), target)
    for item in extra.get("acceptance_mapping") or []:
        if not isinstance(item, dict):
            continue
        ref = str(item.get("from") or item.get("old") or item.get("source") or "").strip()
        target = str(item.get("to") or item.get("new") or item.get("replacement") or "").strip()
        add_control(ref, "map", item.get("reason"), target)

    def has_controlled(old_id: str, old_text: str) -> bool:
        return any(ref and ref in controlled_refs for ref in (old_id, old_text))

    def constraint_problem(text: str) -> str:
        if not text:
            return ""
        for constraint in constraints or []:
            try:
                verdict = assess_constraint(constraint, text)
            except Exception:  # noqa: BLE001 - 约束抽取失败不当作冲突
                continue
            if verdict.get("status") == "conflict":
                return f"与用户硬约束冲突，不能通过验收映射弱化：{constraint}"
        return ""

    missing: list[dict[str, Any]] = []
    for text in after_list:
        if text in before_list:
            continue
        hard_problem = constraint_problem(text)
        if hard_problem:
            missing.append({"old": text, "candidate": text, "reason": hard_problem})
    for index, old_text in enumerate(before_list):
        if old_text in after_list:
            continue
        old_id = before_ids[index] if index < len(before_ids) else ""
        if old_id and old_id in after_ids:
            # 稳定 ACC 编号保留，文本语义变化交由定向独立复核确认覆盖。
            continue
        if authorized and has_controlled(old_id, old_text):
            continue
        # 没有保留稳定编号、没有有效授权/复核的来源，视为删减或替换原有验收。
        if len(after_list) >= len(before_list):
            # 同数量整体重写（例如历史 changes.acceptance）同样需要独立复核而非程序直接裁决语义。
            continue
        missing.append({
            "old": old_text, "candidate": "",
            "reason": "删除或替换了原有验收条目，且缺少人工授权或独立复核确认",
        })
    if not missing:
        return None
    return {"missing_before": missing, "after": after_list,
            "message": "验收修改删减了原有覆盖或违反硬约束：" + "；".join(
                f"{item['old'][:40]}（{item['reason']}）" for item in missing[:3])}

def _acceptance_seq(req: dict[str, Any]) -> int:
    seq = int(req.get("acceptance_id_seq") or 0)
    for value in [*(req.get("acceptance_ids") or []),
                  *(row.get("id") for row in (req.get("acceptance_history") or [])
                    if isinstance(row, dict))]:
        match = re.search(r"-([0-9]+)$", str(value or ""))
        if match:
            seq = max(seq, int(match.group(1)))
    return max(0, seq)


def acceptance_item_ids(req: dict[str, Any]) -> list[str]:
    """稳定验收条目 ID；ID 只增不复用，不依赖当前列表长度。"""
    req_id = str(req.get("id") or "R")
    items = list(req.get("acceptance") or [])
    stored = [str(item) for item in (req.get("acceptance_ids") or []) if str(item).strip()]
    seq = _acceptance_seq(req)
    ids: list[str] = []
    used: set[str] = set()
    for index in range(len(items)):
        candidate = stored[index] if index < len(stored) else ""
        if candidate and candidate not in used:
            ids.append(candidate)
            used.add(candidate)
            continue
        seq += 1
        new_id = f"ACC-{req_id}-{seq:02d}"
        while new_id in used:
            seq += 1
            new_id = f"ACC-{req_id}-{seq:02d}"
        ids.append(new_id)
        used.add(new_id)
    return ids


def _invalid_acceptance_items(req: dict[str, Any]) -> list[dict[str, str]]:
    return [{"id": item_id, "text": str(text),
             "reason": acceptance_semantics(text)["reason"] or "无法按可观察结果判定"}
            for item_id, text in zip(acceptance_item_ids(req), req.get("acceptance") or [])
            if not is_valid_acceptance(text)]


def _reconcile_acceptance_ids(req: dict[str, Any], old_items: list[str],
                              old_ids: list[str], new_items: list[str], *,
                              reason: str, issue_id: str) -> tuple[list[str], list[str], int]:
    """按文本身份保留旧 ID，只为真正新增的条目分配新 ID，删除项保留历史。"""
    from collections import defaultdict
    req_id = str(req.get("id") or "R")
    seq = _acceptance_seq(req)
    available: dict[str, list[str]] = defaultdict(list)
    for text, item_id in zip(old_items, old_ids):
        available[str(text)].append(str(item_id))
    ids: list[str] = []
    used: set[str] = set()
    same_shape = len(old_items) == len(new_items) and len(old_ids) == len(new_items)
    positional = dict(zip(range(len(new_items)), old_ids)) if same_shape else {}
    for index, text in enumerate(new_items):
        bucket = available.get(str(text))
        if bucket:
            item_id = bucket.pop(0)
            if item_id not in used:
                ids.append(item_id)
                used.add(item_id)
                continue
        if same_shape and positional.get(index) and positional[index] not in used:
            item_id = str(positional[index])
            ids.append(item_id)
            used.add(item_id)
            continue
        seq += 1
        item_id = f"ACC-{req_id}-{seq:02d}"
        while any(item_id == old_id for old_id in old_ids) or item_id in used:
            seq += 1
            item_id = f"ACC-{req_id}-{seq:02d}"
        ids.append(item_id)
        used.add(item_id)
    kept = {str(text) for text in new_items}
    history = list(req.get("acceptance_history") or [])
    for text, item_id in zip(old_items, old_ids):
        if str(item_id) in used:
            continue
        history.append({
            "id": str(item_id), "text": str(text), "action": "removed",
            "reason": reason, "issue_id": issue_id,
            "removed_version": None,
        })
    req["acceptance_history"] = history
    return ids, history, seq


def _normalize_acceptance_ops(raw: Any, path: str,
                              req: dict[str, Any]) -> list[dict[str, Any]]:
    if raw in (None, []):
        return []
    if not isinstance(raw, list):
        raise ContractError("INVALID_FIELD", "acceptance_changes 必须是数组", path)
    ids = acceptance_item_ids(req)
    action_aliases = {"delete": "remove"}

    def resolve_item_id(raw_id: Any, action: str, op: dict[str, Any]) -> str:
        # 只接受稳定 ACC ID 原文；别名、正文或旧格式都必须由校验器显式拒绝。
        return str(raw_id or "").strip()

    result: list[dict[str, Any]] = []
    for index, op in enumerate(raw):
        op_path = f"{path}[{index}]"
        if not isinstance(op, dict):
            raise ContractError("INVALID_FIELD", "验收变更项必须是对象", op_path)
        raw_action = str(op.get("action") or "update").strip()
        action = action_aliases.get(raw_action.lower(), raw_action)
        if action not in {"add", "update", "remove", "keep"}:
            raise ContractError("INVALID_ENUM", "验收变更 action 必须是 add/update/remove/keep",
                                f"{op_path}.action", expected=["add", "update", "remove", "keep"],
                                actual_type=type(action).__name__, value=raw_action)
        item_id = resolve_item_id(op.get("id"), action, op) if action != "add" else str(op.get("id") or "").strip()
        text = _text(op.get("text") or op.get("new_text"), f"{op_path}.text",
                     required=action in {"add", "update"})
        if action in {"update", "remove", "keep"} and not item_id:
            raise ContractError("INVALID_FIELD",
                                "验收修改/删除/保留必须给出稳定验收 ID（从给定验收目录逐字复制）",
                                f"{op_path}.id", expected=ids)
        if item_id and action in {"update", "remove", "keep"}:
            if item_id not in ids:
                raise ContractError("UNKNOWN_ACCEPTANCE_ITEM",
                                    f"验收条目不存在：{item_id}（必须逐字复制给定验收目录中的 ID）",
                                    f"{op_path}.id", expected=ids, value=item_id)
        result.append({"id": item_id, "action": action, "text": text,
                       "purpose": _text(op.get("purpose"), f"{op_path}.purpose", required=False),
                       "reason": _text(op.get("reason"), f"{op_path}.reason",
                                       required=False)})
    return result


def _apply_acceptance_changes(req: dict[str, Any], ops: list[dict[str, Any]]) -> None:
    items = list(req.get("acceptance") or [])
    ids = acceptance_item_ids(req)
    seq = _acceptance_seq(req)
    history = list(req.get("acceptance_history") or [])
    req_id = str(req.get("id") or "R")
    for op in ops:
        action = op["action"]
        item_id = op.get("id") or ""
        if action in {"update", "remove"} and item_id not in ids:
            raise ContractError("UNKNOWN_ACCEPTANCE_ITEM",
                                f"需求 {req_id} 没有验收条目 {item_id}", "acceptance_changes.id",
                                expected=ids, value=item_id)
        if action == "add":
            seq += 1
            new_id = f"ACC-{req_id}-{seq:02d}"
            while new_id in ids or any(row.get("id") == new_id for row in history):
                seq += 1
                new_id = f"ACC-{req_id}-{seq:02d}"
            items.append(op["text"])
            ids.append(new_id)
        elif action == "update":
            idx = ids.index(item_id)
            items[idx] = op["text"]
        elif action == "remove":
            idx = ids.index(item_id)
            removed_text = items.pop(idx)
            ids.pop(idx)
            history.append({
                "id": item_id, "text": removed_text, "action": "removed",
                "reason": op.get("reason") or "",
                "issue_id": "",
                "removed_version": None,
            })
    req["acceptance"] = items
    req["acceptance_ids"] = ids
    req["acceptance_id_seq"] = seq
    req["acceptance_history"] = history


def _normalize_change_value(field: str, value: Any) -> Any:
    if field == "priority":
        return value if value in PRIORITIES else "should"
    if field in LIST_FIELDS:
        return _text_list(value, f"changes.{field}")
    return _text(value, f"changes.{field}")


def _canonical_delivery_patch_value(field: str, value: Any) -> Any:
    if field == "app_type" or field == "interaction":
        return DELIVERY_APP_ALIASES.get(str(value).strip().lower(), str(value).strip().lower())
    if field == "delivery":
        return DELIVERY_MODE_ALIASES.get(str(value).strip().lower(), str(value).strip())
    if field == "launch":
        return str(value).strip().lower()
    if field == "entry":
        return str(value).replace("\\", "/")
    if field == "required_artifacts":
        return [str(item).replace("\\", "/") for item in (value or [])]
    return value


def allowed_field_values(field: str, code: str = "") -> list[str]:
    name = str(field or "").split(".")[-1]
    if name in {"action"}:
        return list(ACTIONS)
    if name in {"policy"}:
        return list(POLICIES)
    if name in {"priority"}:
        return list(PRIORITIES)
    if name in {"satisfies"}:
        return ["full", "partial", "declined"]
    if name in {"delivery", "mode", "kind"}:
        return sorted(set(DELIVERY_MODE_ALIASES.values()))
    if name in {"launch"}:
        return list(LAUNCH_MODES)
    if name in {"source"}:
        return list(DELIVERY_FIELD_SOURCES)
    if code == "INVALID_FIELD" and name == "requirement_id":
        return ["R-xx"]
    return []


def _change_text(changes: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in changes.items():
        if isinstance(value, list):
            parts.extend(str(item) for item in value)
        else:
            parts.append(str(value))
    return " ".join(parts)


@dataclass
class Baseline:
    idea: str
    constraints: list[str] = field(default_factory=list)
    product: dict[str, Any] = field(default_factory=dict)
    requirements: list[dict[str, Any]] = field(default_factory=list)
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    decision_table: dict[str, str] = field(default_factory=dict)
    history_suggestions: list[dict[str, Any]] = field(default_factory=list)
    role_docs: dict[str, str] = field(default_factory=dict)
    conditions: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    revisions: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    version: int = 1
    status: str = "draft"
    baseline_id: str = "BL-001"
    published_by: str | None = None
    published_at: str | None = None
    gate: dict[str, Any] | None = None
    stop_reason: str = ""
    constraint_review_candidates: list[dict[str, Any]] = field(default_factory=list)
    fact_checks: list[dict[str, Any]] = field(default_factory=list)
    issue_backlog: list[dict[str, Any]] = field(default_factory=list)
    issue_groups: list[dict[str, Any]] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=lambda: {
        "review_rounds": 0, "revision_calls": 0, "verification_calls": 0,
        "limit": 3, "exhausted": False,
    })

    # ---------- 内容与哈希 ----------

    def content(self) -> dict[str, Any]:
        product = deepcopy(self.product)
        # 工程任务/事实核验记录随快照传递，但不改变需求正文哈希和已完成的版本审查绑定。
        product.pop("engineering_tasks", None)
        product.pop("fact_checks", None)
        return {
            "product": product,
            "requirements": [
                {key: deepcopy(row.get(key)) for key in REQUIREMENT_FIELDS}
                for row in self.requirements
            ],
            "constraints": list(self.constraints),
            "assumptions": [
                {"text": row.get("text"), "verify_by": row.get("verify_by")}
                for row in self.effective_assumptions()
            ],
            "conditions": [
                {"requirement_id": row.get("requirement_id"), "text": row.get("text"),
                 "required": row.get("required")}
                for row in self.conditions
            ],
            "decision_table": deepcopy(self.decision_table),
        }

    @property
    def hash(self) -> str:
        return content_hash(self.content())

    def requirement(self, req_id: str) -> dict[str, Any]:
        for row in self.requirements:
            if row.get("id") == req_id:
                return row
        raise ContractError("UNKNOWN_REQUIREMENT", f"不存在需求 {req_id}", "requirement_id")

    def issue(self, issue_id: str) -> dict[str, Any]:
        for row in self.issues:
            if row.get("id") == issue_id:
                return row
        raise ContractError("UNKNOWN_ISSUE", f"不存在审查问题 {issue_id}", "issue_id")

    def next_requirement_id(self) -> str:
        used = {str(row.get("id")) for row in self.requirements}
        number = 1
        while f"R-{number:02d}" in used:
            number += 1
        return f"R-{number:02d}"

    def _next_id(self, prefix: str, rows: list[dict[str, Any]], width: int = 3) -> str:
        used = {str(row.get("id")) for row in rows}
        number = 1
        while f"{prefix}-{number:0{width}d}" in used:
            number += 1
        return f"{prefix}-{number:0{width}d}"

    def add_decision(self, *, scope: str, choice: str, reason: str, policy: str = "default",
                     issue_id: str = "", requirement_id: str = "") -> dict[str, Any]:
        row = {
            "id": self._next_id("BDEC", self.decisions),
            "scope": scope, "choice": choice, "reason": reason,
            "policy": policy if policy in POLICIES else "default",
            "issue_id": issue_id, "requirement_id": requirement_id,
            "at": now_iso(),
        }
        self.decisions.append(row)
        return row

    # ---------- 审查与问题登记 ----------

    @staticmethod
    def _issue_bigrams(text: str) -> set[str]:
        raw = re.sub(r"\s+", "", str(text or ""))
        return {raw[i:i + 2] for i in range(max(0, len(raw) - 1))}

    @classmethod
    def _issue_group_score(cls, left: dict[str, Any], right: dict[str, Any]) -> float:
        lkey = str(left.get("root_cause_key") or "").strip()
        rkey = str(right.get("root_cause_key") or "").strip()
        lt = {str(x) for x in (left.get("target_refs") or [])}
        rt = {str(x) for x in (right.get("target_refs") or [])}
        union = lt | rt
        structural = len(lt & rt) / len(union) if union else 0.0
        same_field = 1.0 if left.get("field") == right.get("field") else 0.0
        same_req = 1.0 if left.get("requirement_id") == right.get("requirement_id") else 0.0
        ltext = " ".join(str(left.get(k) or "") for k in ("text", "counterexample"))
        rtext = " ".join(str(right.get(k) or "") for k in ("text", "counterexample"))
        lb, rb = cls._issue_bigrams(ltext), cls._issue_bigrams(rtext)
        text_sim = len(lb & rb) / len(lb | rb) if lb | rb else 0.0
        shared_specific = any(
            ref.startswith("decision_table.") and ref in rt
            for ref in lt if ref.startswith("decision_table.")
        ) or any(
            ref.endswith(".rules") and ref in rt
            for ref in lt if ref.endswith(".rules")
        )
        base = (0.50 * structural + 0.15 * same_field + 0.10 * same_req
                + 0.15 * text_sim + (0.15 if shared_specific else 0.0))
        structural_fields = {"actors", "trigger", "normal_flow", "exceptions"}
        if (same_req and left.get("system") and right.get("system")
                and str(left.get("field") or "") in structural_fields
                and str(right.get("field") or "") in structural_fields):
            # 同一需求的结构字段缺口属于同一根因，一次修订统一补齐即可。
            base = max(base, 0.80)
        # 同一需求同一字段上的不同缺陷不能只因结构相同就合并；
        # root_cause_key 只是协调者建议，必须与结构/文本证据共同支持。
        same_exact_slot = (same_field and same_req)
        if same_exact_slot and text_sim < 0.5:
            base = min(base, 0.30)
        if lkey and lkey == rkey and base >= 0.20:
            base += 0.15
        return base

    def sync_issue_groups(self, issues: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """把当前开放报告按根因归组；保留全部报告/反例，不丢弃独立问题。"""
        pool = [row for row in (issues if issues is not None else self.open_issues())
                if isinstance(row, dict) and row.get("status") == "open"
                and str(row.get("category") or "requirement_defect") == "requirement_defect"]
        if not pool:
            return self.issue_groups
        index = {str(row.get("id")): pos for pos, row in enumerate(pool)}
        parent = list(range(len(pool)))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for i in range(len(pool)):
            for j in range(i + 1, len(pool)):
                if self._issue_group_score(pool[i], pool[j]) >= 0.38:
                    union(i, j)
        components: dict[int, list[dict[str, Any]]] = {}
        for pos, row in enumerate(pool):
            components.setdefault(find(pos), []).append(row)
        old_groups = {frozenset(str(i) for i in (g.get("issue_ids") or [])): g
                      for g in self.issue_groups}
        used_ids = {str(g.get("id")) for g in self.issue_groups}
        next_no = len(used_ids) + 1
        groups: list[dict[str, Any]] = []
        for member_rows in components.values():
            issue_ids = [str(row.get("id")) for row in member_rows]
            key = frozenset(issue_ids)
            existing = old_groups.get(key)
            if existing:
                gid = str(existing.get("id"))
            else:
                while f"GRP-{next_no:03d}" in used_ids:
                    next_no += 1
                gid = f"GRP-{next_no:03d}"
                used_ids.add(gid)
                next_no += 1
            shared_refs = sorted(set.intersection(*[
                {str(ref) for ref in (row.get("target_refs") or [])}
                for row in member_rows])) if member_rows else []
            root_keys = {str(row.get("root_cause_key") or "").strip()
                         for row in member_rows if row.get("root_cause_key")}
            root_key = next(iter(root_keys)) if len(root_keys) == 1 else ""
            root_rule = root_key or (
                "共享规则/字段 " + "、".join(shared_refs[:4]) if shared_refs
                else f"{member_rows[0].get('requirement_id') or 'product'} "
                     f"{member_rows[0].get('field') or 'general'} 同类根因")
            reports = [{
                "issue_id": row.get("id"), "role": row.get("role"),
                "requirement_id": row.get("requirement_id"),
                "field": row.get("field"),
                "target_refs": list(row.get("target_refs") or []),
                "text": row.get("text") or "",
                "consequence": row.get("consequence") or "",
                "counterexample": row.get("counterexample") or "",
            } for row in member_rows]
            group = {
                "id": gid,
                "primary_issue_id": issue_ids[0],
                "issue_ids": issue_ids,
                "root_rule": root_rule,
                "root_cause_key": root_key,
                "reports": reports,
                "counterexamples": [row["counterexample"] for row in reports
                                    if row["counterexample"]],
                "roles": sorted({str(row.get("role") or "") for row in member_rows if row.get("role")}),
                "proposed_resolution": (existing or {}).get("proposed_resolution", ""),
                "verification": (existing or {}).get("verification", ""),
                "status": (existing or {}).get("status", "open"),
                "version": self.version,
            }
            groups.append(group)
            for row in member_rows:
                row["group_id"] = gid
                row["group_root_rule"] = root_rule
                row["group_issue_ids"] = issue_ids
        # preserve historical resolved groups not in current pool
        historical = [g for g in self.issue_groups
                      if str(g.get("status")) == "resolved"
                      and not set(g.get("issue_ids") or []) & set(index)]
        self.issue_groups = historical + groups
        return groups

    def group_for_issue(self, issue_id: str) -> dict[str, Any] | None:
        for group in self.issue_groups:
            if str(issue_id) in [str(item) for item in (group.get("issue_ids") or [])]:
                return group
        return None

    def add_reviews_for_all(self, *, round_no: int = 1,
                            roles: tuple[str, ...] = REQUIRED_REVIEW_ROLES) -> None:
        for role in roles:
            if any(row.get("role") == role and self.review_row_valid(row)
                   for row in self.reviews):
                continue
            self.add_reviews(role, [], round_no=round_no)

    def _create_review_issue(self, item: dict[str, Any], *, role_id: str, round_no: int,
                             version: int, digest: str) -> dict[str, Any]:
        category = str(item.get("category") or "requirement_defect")
        requirement_id = item["requirement_id"]
        field_name = item["field"]
        target_refs = list(item.get("target_refs") or [])
        if not target_refs:
            canonical = _canonical_issue_path(requirement_id, field_name)
            target_refs = [canonical] if canonical else [requirement_id]
        requirement_refs = list(item.get("requirement_refs") or [requirement_id])
        issue = {
            "id": self._next_id("ISS", self.issues),
            "role": role_id,
            "round": round_no,
            "requirement_id": requirement_id,
            "field": field_name,
            "kind": item.get("kind", field_name),
            "category": category,
            "text": item["text"],
            "consequence": item["consequence"],
            "suggestion": item["suggestion"],
            "severity": item.get("severity", "major"),
            "blocking": category == "requirement_defect",
            "status": "open" if category == "requirement_defect" else {
                "optional_enhancement": "deferred",
                "implementation_risk": "handed_off",
                "fact_to_verify": "fact_pending",
            }.get(category, "open"),
            "opened_version": version,
            "opened_hash": digest,
            "opened_at": now_iso(),
            "target_field": field_name,
            "target_path": _canonical_issue_path(requirement_id, field_name),
            "target_refs": target_refs,
            "requirement_refs": requirement_refs,
            "counterexample": str(item.get("counterexample") or ""),
            "evidence_refs": list(item.get("evidence_refs") or []),
            "verification": str(item.get("verification") or ""),
            "root_cause_key": str(item.get("root_cause_key") or "").strip(),
            "related_reports": [],
            "revision_id": None,
            "resolution": None,
            "fix_attempts": 0,
            "failed_fixes": [],
            "diagnosis": None,
        }
        if category == "optional_enhancement":
            issue["resolution"] = {
                "disposition": "archived_optional",
                "note": "可选增强归档，不升级为本版阻断",
                "at": now_iso(),
            }
            self.history_suggestions.append({
                "kind": "suggestion", "text": item["text"],
                "outcome": "archived_optional",
                "reason": "可选增强，不进入本版必需范围",
            })
        elif category == "implementation_risk":
            tasks = self.product.setdefault("engineering_tasks", [])
            task_id = self._next_id("ENG", tasks)
            task = {
                "id": task_id,
                "issue_id": issue["id"],
                "category": "implementation_risk",
                "summary": item["text"],
                "consequence": item["consequence"],
                "suggestion": item["suggestion"],
                "target_refs": target_refs,
                "requirement_refs": requirement_refs,
                "acceptance_refs": [ref for ref in target_refs
                                    if isinstance(ref, str) and (
                                        ".acceptance" in ref or ref.startswith("ACC-"))],
                "decision_refs": [str(row.get("id")) for row in self.decisions
                                  if str(row.get("issue_id") or "") == issue["id"]],
                "evidence": item.get("counterexample") or "",
                "evidence_refs": list(item.get("evidence_refs") or []),
                "verification": item.get("verification") or
                "在对应实现、设计与测试任务中关闭并附可复核证据",
                "status": "open",
                "closing_evidence_required": True,
                "task_type": ("test" if item.get("rule_status") == "determined" else "implementation"),
                "rule_status": str(item.get("rule_status") or ""),
                "rule_refs": list(item.get("rule_refs") or []),
                "unique_expectation": str(item.get("unique_expectation") or ""),
                "preconditions": list(item.get("preconditions") or []),
                "source_version": version,
                "source_hash": digest,
                "at": now_iso(),
            }
            tasks.append(task)
            issue["task_id"] = task_id
            issue["resolution"] = {
                "disposition": "implementation_task",
                "task_id": task_id,
                "note": "实现风险转入下游工程任务，不要求改写需求",
                "at": now_iso(),
            }
        elif category == "fact_to_verify":
            check = {
                "id": self._next_id("FACT", self.fact_checks),
                "issue_id": issue["id"],
                "proposition": item["text"],
                "target_environment": item.get("environment") or "unspecified",
                "method": item.get("method") or "not_run",
                "result": "",
                "evidence_location": "",
                "scope": item.get("scope") or "current_target_environment",
                "verified": False,
                "source_version": version,
                "source_hash": digest,
                "target_refs": target_refs,
                "requirement_refs": requirement_refs,
                "at": now_iso(),
            }
            self.fact_checks.append(check)
            issue["fact_check_id"] = check["id"]
        if item.get("rule_status"):
            issue["rule_status"] = str(item.get("rule_status"))
        if item.get("rule_refs"):
            issue["rule_refs"] = list(item.get("rule_refs"))
            issue["unique_expectation"] = str(item.get("unique_expectation") or "")
            issue["preconditions"] = list(item.get("preconditions") or [])
        if item.get("origin"):
            issue["origin"] = str(item.get("origin"))
        if item.get("related_issue_id"):
            issue["related_issue_id"] = str(item.get("related_issue_id"))
        # 同一结构化目标的残留问题沿用原根因编号与修复预算，不能靠换编号重置失败次数。
        prior = next((row for row in reversed(self.issues)
                      if row.get("requirement_id") == requirement_id
                      and row.get("field") == field_name
                      and (int(row.get("fix_attempts") or 0) > 0
                           or row.get("failed_fixes"))), None)
        if prior is not None:
            issue.setdefault("origin", "residual")
            issue["root_issue_id"] = prior.get("root_issue_id") or prior.get("id")
            issue["fix_attempts"] = int(prior.get("fix_attempts") or 0)
            issue["failed_fixes"] = deepcopy(prior.get("failed_fixes") or [])
            issue["inherited_from"] = prior.get("id")
        return issue

    def add_reviews(self, role_id: str, raw_issues: list[dict[str, Any]], *,
                    round_no: int) -> list[dict[str, Any]]:
        version, digest = self.version, self.hash
        added: list[dict[str, Any]] = []
        new_count = 0
        for item in raw_issues:
            category = str(item.get("category") or "requirement_defect")
            norm_text = re.sub(r"\s+", "", item["text"]).lower()
            duplicate = None
            for row in self.issues:
                if (row.get("requirement_id") == item["requirement_id"]
                        and row.get("field") == item["field"]
                        and row.get("status") in {"open", "pending_verification",
                                                  "fact_pending"}):
                    duplicate = row
                    break
            if duplicate is not None:
                same_text = (re.sub(r"\s+", "", str(duplicate.get("text") or "")).lower()
                             == norm_text)
                if not same_text:
                    # 同目标同字段的重复提出关联到旧问题，沿用原编号，不新开阻断。
                    duplicate.setdefault("related_reports", []).append({
                        "role": role_id, "round": round_no, "text": item["text"],
                        "counterexample": item.get("counterexample") or "",
                        "evidence_refs": list(item.get("evidence_refs") or []),
                        "opened_version": version, "opened_hash": digest,
                    })
                    if not duplicate.get("counterexample") and item.get("counterexample"):
                        duplicate["counterexample"] = item["counterexample"]
                continue
            closed_same = next((row for row in self.issues
                                if row.get("requirement_id") == item["requirement_id"]
                                and row.get("field") == item["field"]
                                and row.get("status") in {"resolved", "deferred"}), None)
            if closed_same is not None:
                new_evidence = set(item.get("evidence_refs") or []) - set(
                    closed_same.get("evidence_refs") or [])
                same_version = closed_same.get("closed_version") == self.version
                if _issues_similar(closed_same.get("text", ""), item["text"]) \
                        and same_version and not new_evidence:
                    continue
            if new_count >= MAX_NEW_ISSUES_PER_REVIEW:
                if len(self.issue_backlog) < MAX_ISSUE_BACKLOG:
                    self.issue_backlog.append({
                        **deepcopy(item), "role": role_id, "round": round_no,
                        "category": category, "source_version": version,
                        "source_hash": digest,
                    })
                continue
            issue = self._create_review_issue(
                item, role_id=role_id, round_no=round_no, version=version, digest=digest)
            self.issues.append(issue)
            new_count += 1
            added.append(issue)
        task_id = self.review_task_key(role_id)
        self.reviews.append({
            "role": role_id, "round": round_no, "baseline_version": version,
            "baseline_hash": digest,
            "review_protocol_version": REVIEW_PROTOCOL_VERSION,
            "task_id": task_id,
            "issue_ids": [row["id"] for row in added],
            "reviewed_at": now_iso(), "verdict": "issues" if added else "clean",
        })
        tasks = self.budget.setdefault("review_tasks", {})
        entry = tasks.setdefault(task_id, {
            "task_id": task_id, "role": role_id,
            "baseline_version": version, "baseline_hash": digest,
            "review_protocol_version": REVIEW_PROTOCOL_VERSION,
            "attempts": 0,
        })
        entry.update({
            "status": "done", "completed_at": now_iso(),
            "issue_ids": [row["id"] for row in added],
            "verdict": "issues" if added else "clean",
        })
        pending_review = self.budget.get("pending_review")
        if isinstance(pending_review, dict) and pending_review.get("version") == self.version:
            pending_review["pending_roles"] = self.pending_review_roles()
            pending_review["updated_at"] = now_iso()
        return added

    def drain_issue_backlog(self, limit: int = 2) -> list[dict[str, Any]]:
        """按批次把保存的审查候选转为问题，不静默丢弃真实缺陷。"""
        if not self.issue_backlog or limit <= 0:
            return []
        drained: list[dict[str, Any]] = []
        while self.issue_backlog and len(drained) < limit:
            item = self.issue_backlog.pop(0)
            # 同目标同字段已有未关闭问题时关联到旧问题，沿用旧编号。
            duplicate = next((row for row in self.issues
                              if row.get("requirement_id") == item.get("requirement_id")
                              and row.get("field") == item.get("field")
                              and row.get("status") in {"open", "pending_verification",
                                                        "fact_pending"}), None)
            if duplicate is not None:
                duplicate.setdefault("related_reports", []).append({
                    "role": item.get("role") or "backlog",
                    "round": item.get("round") or 0,
                    "text": item.get("text") or "",
                    "counterexample": item.get("counterexample") or "",
                    "evidence_refs": list(item.get("evidence_refs") or []),
                })
                continue
            issue = self._create_review_issue(
                item, role_id=str(item.get("role") or "backlog"),
                round_no=int(item.get("round") or 0),
                version=int(item.get("source_version") or self.version),
                digest=str(item.get("source_hash") or self.hash))
            self.issues.append(issue)
            drained.append(issue)
        return drained

    def apply_fact_verification(self, issue_id: str, *, result: str,
                                evidence_location: str, scope: str = "",
                                environment: str = "", method: str = "") -> dict[str, Any] | None:
        check = next((row for row in self.fact_checks
                      if row.get("issue_id") == issue_id), None)
        if check is None:
            return None
        result_text = str(result or "").strip()
        location = str(evidence_location or "").strip()
        if not result_text or not location:
            raise ContractError("FACT_EVIDENCE_REQUIRED",
                                "事实核验必须提供实际结果与证据位置，不能编造已验证",
                                "fact_checks")
        check.update({
            "result": result_text, "evidence_location": location,
            "scope": str(scope or check.get("scope") or ""),
            "target_environment": str(environment or check.get("target_environment") or ""),
            "method": str(method or check.get("method") or ""),
            "verified": True, "verified_at": now_iso(),
        })
        try:
            issue = self.issue(issue_id)
        except ContractError:
            return check
        issue["status"] = "resolved"
        issue["closed_version"] = self.version
        issue["closed_hash"] = self.hash
        issue["resolution"] = {
            "verified_by": "fact_check",
            "note": f"事实核验结果：{result_text}",
            "evidence_location": location,
            "scope": check.get("scope", ""),
            "baseline_version": self.version,
            "baseline_hash": self.hash,
            "at": now_iso(),
        }
        return check

    def ensure_structural_issues(self, *, round_no: int, role_id: str = "ba") -> list[dict[str, Any]]:
        """把门禁能确定的字段缺口登记成可修订问题，避免靠人工兜底。"""
        added: list[dict[str, Any]] = []
        product = self.product or {}
        product_missing = []
        if not product.get("target_users"):
            product_missing.append(("target_users", "缺少目标用户", "无法判断产品面向谁，验收口径不完整"))
        if not product.get("scenarios"):
            product_missing.append(("scenarios", "缺少使用场景", "无法判断用户流程是否完整"))
        for field_name, text, consequence in product_missing:
            added.extend(self._ensure_issue(
                role_id=role_id, round_no=round_no, requirement_id="product",
                field_name=field_name, kind="coverage", text=text,
                consequence=consequence, suggestion="补充产品目标用户与核心使用场景",
                severity="blocking", blocking=True))
        for req in self.requirements:
            req_id = req["id"]
            if not req.get("actors"):
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req_id,
                    field_name="actors", kind="flow", text="未定义参与者",
                    consequence="无法判断由谁触发与完成该需求",
                    suggestion="明确参与该需求的用户角色", severity="blocking"))
            if not req.get("trigger"):
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req_id,
                    field_name="trigger", kind="flow", text="未定义触发方式",
                    consequence="无法判断需求在何时被触发",
                    suggestion="补充需求的触发方式", severity="blocking"))
            if not req.get("normal_flow"):
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req_id,
                    field_name="normal_flow", kind="flow", text="缺少正常流程",
                    consequence="无法形成可执行的验收步骤",
                    suggestion="补充正常流程与预期结果", severity="blocking"))
            if not req.get("exceptions"):
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req_id,
                    field_name="exceptions", kind="boundary", text="缺少异常与边界规则",
                    consequence="异常输入或边界状态没有明确处理，验收无法判定",
                    suggestion="补充异常输入、边界条件与对应处理规则", severity="blocking"))
            acceptance_items = list(req.get("acceptance") or [])
            invalid_acceptance = _invalid_acceptance_items(req)
            if not acceptance_items or invalid_acceptance:
                if invalid_acceptance:
                    bad_parts = [f"{item['id']}「{item['text'][:60]}」：{item['reason']}"
                                 for item in invalid_acceptance[:2]]
                    issue_text = "存在不可判定的验收条件：" + "；".join(bad_parts)
                    issue_suggestion = (
                        "按「动作→可观察结果」改写上述条目（已有条目用 acceptance_changes "
                        "按对应 ID 替换，不要只追加新验收而保留原条目）；" + "；".join(bad_parts))
                    extra = {
                        "counterexample": "；".join(bad_parts) + "；无法按可观察结果判定该需求是否完成",
                    }
                else:
                    issue_text = "缺少可判定的验收条件"
                    issue_suggestion = "补充带输入/操作与可观察预期结果的验收条件"
                    extra = {}
                extra["gate_check"] = "acceptance_decidable"
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req_id,
                    field_name="acceptance", kind="acceptance", text=issue_text,
                    consequence="无法按可观察结果判断该需求是否完成",
                    suggestion=issue_suggestion, severity="blocking", extra=extra))
        # 候选约束问题写入持久化控制记录，由现有 BA/技术角色逐条复核。
        self.sync_constraint_candidates()
        for req in self.requirements:
            for dependency in req.get("external_dependencies") or []:
                matched = [c for c in self.conditions
                           if c.get("requirement_id") == req["id"] and c.get("text") == dependency]
                if matched and all(c.get("status") == "satisfied" for c in matched):
                    continue
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req["id"],
                    field_name="dependency", kind="dependency",
                    text=f"开发外部依赖尚未落实：{dependency}",
                    consequence="外部依赖未准备好会阻塞实现与验收",
                    suggestion="补齐并落实该外部依赖，或说明可替代方案",
                    severity="blocking"))
        open_cond = [row for row in self.conditions
                     if row.get("required", True) and row.get("status") != "satisfied"]
        for cond in open_cond:
            added.extend(self._ensure_issue(
                role_id=role_id, round_no=round_no,
                requirement_id=cond.get("requirement_id") or "product",
                field_name="precondition", kind="precondition",
                text=f"必需条件尚未落实：{cond.get('text')}",
                consequence="条件未落实前无法进入下一阶段",
                suggestion="落实该条件，或在审查中将其明确移出本版",
                severity="blocking"))
        for hit in self.human_pending_decisions()[:4]:
            label = hit["label"]
            requirement_id = label.split(".")[0] if label.startswith("R-") else "product"
            added.extend(self._ensure_issue(
                role_id=role_id, round_no=round_no,
                requirement_id=requirement_id, field_name="decision", kind="scope",
                text=f"仍把普通取舍留给人工决定（{label}）：{hit['snippet']}",
                consequence="本流程不等待人工逐题决策，残留人工待办会导致无法收敛与自动发布",
                suggestion="按统一政策选定唯一生效默认值并写入 decision_table 与需求正文，"
                           "未采纳项移入 history_suggestions 或 non_goals；只有硬约束冲突或"
                           "必要外部条件确实无法取得时才标记阻塞",
                severity="blocking", blocking=True))
        return added

    def _ensure_issue(self, *, role_id: str, round_no: int, requirement_id: str,
                      field_name: str, kind: str, text: str, consequence: str,
                      suggestion: str, severity: str, blocking: bool = True,
                      extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        for row in self.issues:
            if (row.get("requirement_id") == requirement_id
                    and row.get("field") == field_name
                    and row.get("status") in {"open", "pending_verification"}):
                return []
        issue = {
            "id": self._next_id("ISS", self.issues), "role": role_id,
            "round": round_no, "requirement_id": requirement_id,
            "field": field_name, "kind": kind, "text": text,
            "consequence": consequence, "suggestion": suggestion,
            "severity": severity, "blocking": blocking, "status": "open",
            "opened_version": self.version, "opened_hash": self.hash,
            "opened_at": now_iso(),
            "revision_id": None, "resolution": None, "system": True,
            "category": "requirement_defect",
            "target_field": field_name,
            "target_path": _canonical_issue_path(requirement_id, field_name),
            "target_refs": ([_canonical_issue_path(requirement_id, field_name)]
                            if _canonical_issue_path(requirement_id, field_name)
                            else [requirement_id]),
            "requirement_refs": [requirement_id],
            "counterexample": f"{text}；影响：{consequence}",
            "evidence_refs": [],
            "verification": "",
            "related_reports": [],
            "fix_attempts": 0, "failed_fixes": [], "diagnosis": None,
        }
        if extra:
            issue.update(extra)
        self.issues.append(issue)
        return [issue]

    def ensure_issue_targets(self) -> list[dict[str, Any]]:
        """兼容历史问题：只按已有结构化编号/字段补齐目标路径，不解析自由文本猜字段。"""
        backfilled: list[dict[str, Any]] = []
        for issue in self.issues:
            if not isinstance(issue, dict):
                continue
            before = str(issue.get("target_path") or "")
            if not issue.get("target_field"):
                issue["target_field"] = str(issue.get("field") or "")
            if not issue.get("category"):
                issue["category"] = "requirement_defect"
            if not issue.get("target_refs"):
                canonical_ref = _canonical_issue_path(
                    str(issue.get("requirement_id") or ""),
                    str(issue.get("field") or issue.get("target_field") or ""))
                if canonical_ref:
                    issue["target_refs"] = [canonical_ref]
            if not issue.get("requirement_refs"):
                issue["requirement_refs"] = [str(issue.get("requirement_id") or "product")]
            if not before:
                path = _canonical_issue_path(
                    str(issue.get("requirement_id") or ""),
                    str(issue.get("field") or ""))
                if path:
                    issue["target_path"] = path
                elif issue.get("kind") == "behavior_conflict":
                    refs = [str(issue.get("left_ref") or ""),
                            str(issue.get("right_ref") or "")]
                    refs = [ref for ref in refs if ref]
                    if refs:
                        issue["target_refs"] = refs
            if issue.get("kind") == "behavior_conflict" and not before:
                refs = [str(issue.get("left_ref") or ""),
                        str(issue.get("right_ref") or "")]
                refs = [ref for ref in refs if ref]
                if refs:
                    issue["target_refs"] = refs
            if not before and issue.get("target_path"):
                backfilled.append({
                    "issue_id": issue.get("id"),
                    "target_path": issue.get("target_path"),
                    "source": "requirement_id+field",
                })
            elif not before and issue.get("target_refs"):
                backfilled.append({
                    "issue_id": issue.get("id"),
                    "target_refs": list(issue.get("target_refs") or []),
                    "source": "behavior_refs",
                })
        if backfilled:
            log = self.budget.setdefault("issue_target_backfills", [])
            known = {(row.get("issue_id"), row.get("target_path"),
                      tuple(row.get("target_refs") or [])) for row in log}
            for row in backfilled:
                key = (row.get("issue_id"), row.get("target_path"),
                       tuple(row.get("target_refs") or []))
                if key not in known:
                    log.append(row)
                    known.add(key)
        return backfilled

    def issue_target_path(self, issue: dict[str, Any]) -> str:
        path = str(issue.get("target_path") or "")
        if not path:
            path = _canonical_issue_path(
                str(issue.get("requirement_id") or ""),
                str(issue.get("field") or issue.get("target_field") or ""))
            if path:
                issue["target_path"] = path
        return path

    def _read_target_path(self, path: str) -> Any:
        if not path:
            return None
        if path.startswith("product."):
            current: Any = self.product or {}
            for part in path.split(".")[1:]:
                if isinstance(current, dict) and part in current:
                    current = current[part]
                else:
                    return None
            return current
        if path.startswith("R-"):
            req_id, _, field_name = path.partition(".")
            row = next((item for item in self.requirements
                        if item.get("id") == req_id), None)
            if row is None:
                return None
            return row.get(field_name) if field_name else row
        if path.startswith("decision_table."):
            return (self.decision_table or {}).get(path.split(".", 1)[1])
        if path.startswith(("BDEC:", "BDEC-")):
            body = path.split(":", 1)[1] if path.startswith("BDEC:") else path
            decision_id, _, field_name = body.partition(".")
            row = next((item for item in self.decisions
                        if item.get("id") == decision_id), None)
            if row is None:
                return None
            return row.get(field_name) if field_name else row
        if path.startswith(("ASM:", "ASM-")):
            body = path.split(":", 1)[1] if path.startswith("ASM:") else path
            asm_id, _, field_name = body.partition(".")
            row = next((item for item in self.assumptions
                        if item.get("id") == asm_id), None)
            if row is None:
                return None
            return row.get(field_name) if field_name else row
        return None

    def issue_target_value(self, issue: dict[str, Any]) -> Any:
        return self._read_target_path(self.issue_target_path(issue))

    def _behavior_ref_value(self, ref: str, *, decisions=None,
                            decision_table=None) -> Any:
        ref = str(ref or "")
        decisions = self.decisions if decisions is None else decisions
        decision_table = self.decision_table if decision_table is None else decision_table
        if ref.startswith("BDEC:"):
            decision_id = ref.split(":", 1)[1]
            row = next((item for item in decisions
                        if item.get("id") == decision_id), None)
            return str(row.get("choice") or "") if row is not None else None
        if ref.startswith("BDEC-"):
            row = next((item for item in decisions
                        if item.get("id") == ref), None)
            return str(row.get("choice") or "") if row is not None else None
        if ref.startswith("decision_table."):
            key = ref.split(".", 1)[1]
            return str(decision_table.get(key) or "") if key in decision_table else None
        return None

    def effective_assumptions(self) -> list[dict[str, Any]]:
        """当前生效假设视图：被决定取代的旧假设保留历史但不进入下游与模型上下文。"""
        return [row for row in self.assumptions
                if not isinstance(row, dict) or str(row.get("status") or "") != "superseded"]

    def supersede_assumption(self, assumption_id: str, *, replaced_by: str, reason: str,
                             issue_id: str = "") -> dict[str, Any]:
        row = next((item for item in self.assumptions
                    if item.get("id") == assumption_id), None)
        if row is None:
            raise ContractError("UNKNOWN_ASSUMPTION", f"不存在假设 {assumption_id}",
                                "assumption_updates")
        row["status"] = "superseded"
        row["superseded_by"] = str(replaced_by or "")
        row["superseded_reason"] = str(reason or "")
        row["superseded_version"] = self.version + 1
        self.history_suggestions.append({
            "kind": "assumption", "id": assumption_id, "text": row.get("text", ""),
            "outcome": "superseded", "reason": str(reason or ""),
            "replaced_by": str(replaced_by or ""), "issue_id": issue_id,
            "superseded_in_version": self.version + 1,
        })
        return row

    def open_issues(self) -> list[dict[str, Any]]:
        return [row for row in self.issues
                if row.get("status") in {"open", "pending_verification"}]

    def refresh_decision_issues(self) -> None:
        """确定性复核：当前正文已无人工待办表述时，关闭旧的系统误报问题。"""
        if self.human_pending_decisions():
            return
        for row in self.issues:
            if (row.get("status") in {"open", "pending_verification"}
                    and row.get("system")
                    and row.get("field") == "decision"
                    and str(row.get("text") or "").startswith("仍把普通取舍留给人工决定")):
                row["status"] = "resolved"
                row["resolution"] = {
                    "verified_by": "system",
                    "note": "系统复核：当前需求稿已无留给人工决定的待办表述",
                    "baseline_version": self.version,
                    "baseline_hash": self.hash,
                    "at": now_iso(),
                }

    def human_pending_decisions(self) -> list[dict[str, str]]:
        """找出仍把普通取舍留给人工决定的表述；本流程要求协调者自动裁决。"""
        pattern = re.compile(
            r"(?:须|需|待|等待|交由?|留给|留待|由|要求|提交)(?:人工|用户|需求方|业务方)"
            r"(?:裁决|决定|确认|拍板)|(?:须|需|待|等待|交由?|留给|留待|要求|等待)人工|"
            r"保留(?:少数|争议)意见[^。；;]{0,40}(?:裁决|决定|人工)")
        negations = re.compile(r"无|不|非|免|没有|毋须|无需|不必|不需|不存在|禁止|避免|严禁")
        hits: list[dict[str, str]] = []

        def scan(label: str, text: Any) -> None:
            raw = str(text or "")
            for match in pattern.finditer(raw):
                prefix = raw[max(0, match.start() - 16):match.start()]
                clause = re.split(r"[，,。；;：:]", prefix)[-1]
                suffix = raw[match.end():match.end() + 8]
                if negations.search(clause) or re.match(r"\s*[】\]）)]?\s*[:：]?\s*(?:无|否|不需要|不构成|不存在)", suffix):
                    continue
                snippet = re.sub(r"\s+", " ", raw).strip()
                hits.append({
                    "label": label,
                    "snippet": snippet if len(snippet) <= 80 else snippet[:80] + "…",
                    "match": match.group(0),
                })
                break

        # 只扫描当前生效正文；reason、历史建议、未采纳方案与默认非目标理由
        # 只用于解释和归档，不能凭其中的词自动生成当前阻断事项。
        for key, value in (self.decision_table or {}).items():
            scan(f"decision_table.{key}", value)
        for row in self.decisions:
            scan(str(row.get("id") or "决定"), row.get("choice") or "")
        for req in self.requirements:
            for field_name in ("text", "exceptions", "rules", "acceptance", "preconditions"):
                value = req.get(field_name)
                values = value if isinstance(value, list) else [value]
                for item in values:
                    scan(f"{req['id']}.{field_name}", item)
        for field_name in ("goal", "target_users", "scenarios", "platform", "launch_conditions"):
            for item in (self.product.get(field_name) or []):
                scan(f"product.{field_name}", item)
        for row in self.product.get("non_goals") or []:
            scan("product.non_goals", row.get("item", ""))
        return hits

    def stale_references(self) -> list[tuple[str, str]]:
        """找出不在当前需求集合里的 R-xx 引用；AC-R001-01 这类验收编号不受影响。"""
        valid = {str(row.get("id")) for row in self.requirements}
        token_re = re.compile(r"(?<![A-Za-z0-9-])R-\d{2,}(?![A-Za-z0-9-])")
        found: list[tuple[str, str]] = []

        def scan(label: str, value: Any) -> None:
            values = value if isinstance(value, list) else [value]
            for item in values:
                if not isinstance(item, str):
                    continue
                for token in token_re.findall(item):
                    if token not in valid and (label, token) not in found:
                        found.append((label, token))

        for req in self.requirements:
            for field_name in ("text", "user_goal", "trigger", "normal_flow",
                               "exceptions", "rules", "preconditions",
                               "external_dependencies", "assumptions"):
                scan(f"{req.get('id')}.{field_name}", req.get(field_name))
        for field_name in ("goal", "scenarios", "platform", "launch_conditions"):
            scan(f"product.{field_name}", self.product.get(field_name))
        for row in self.assumptions:
            scan(str(row.get("id") or "假设"), row.get("text"))
        for row in self.decisions:
            scan(str(row.get("id") or "决定"), f"{row.get('scope') or ''} {row.get('choice') or ''}")
        for key, value in (self.decision_table or {}).items():
            scan(f"decision_table.{key}", value)
        return found

    def _constraint_conflict(self, text: str) -> str | None:
        for constraint in self.constraints:
            verdict = assess_constraint(constraint, text)
            if verdict["status"] == "conflict":
                return f"与硬约束冲突：{constraint}（{verdict['subject']}）"
        return None

    def _apply_assumption_updates(self, updates: list[dict[str, Any]], *,
                                  issue_id: str = "", reason: str = "") -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
        result = deepcopy(self.assumptions)
        notes: list[str] = []
        history: list[dict[str, Any]] = []
        for row in updates:
            action = row.get("action", "update")
            item_id = str(row.get("id") or "")
            if action == "add":
                new_id = item_id or self._next_id("ASM", result)
                existing = next((item for item in result if item.get("id") == new_id), None)
                if existing is not None:
                    if (existing.get("text") == row["text"]
                            and existing.get("verify_by") == row["verify_by"]):
                        continue
                    raise ContractError("DUPLICATE_ASSUMPTION", f"假设编号已存在：{new_id}", "assumption_updates")
                if not item_id and any(
                        item.get("text") == row["text"]
                        and item.get("verify_by") == row["verify_by"] for item in result):
                    continue
                result.append({
                    "id": new_id, "text": row["text"], "verify_by": row["verify_by"],
                    "status": "unverified", "source": "coordinator",
                })
                notes.append(f"assumption:{new_id}+")
                continue
            target = next((existing for existing in result if existing.get("id") == item_id), None)
            if target is None:
                if action == "remove":
                    continue
                raise ContractError("UNKNOWN_ASSUMPTION", f"不存在假设 {item_id}", "assumption_updates")
            if action in {"remove", "supersede"}:
                target["status"] = "superseded"
                target["superseded_by"] = str(row.get("replaced_by") or issue_id or "")
                target["superseded_reason"] = str(row.get("reason") or reason or "")
                target["superseded_version"] = self.version + 1
                history.append({
                    "kind": "assumption", "id": item_id, "text": target.get("text", ""),
                    "outcome": "superseded", "reason": target.get("superseded_reason") or reason,
                    "replaced_by": target.get("superseded_by", ""),
                    "issue_id": issue_id,
                    "superseded_in_version": self.version + 1,
                })
                notes.append(f"assumption:{item_id}-")
            elif action == "update":
                changed = False
                old_text = target.get("text", "")
                new_text = row.get("text", old_text)
                new_verify = row.get("verify_by", target.get("verify_by", ""))
                if target.get("text") != new_text:
                    target["text"] = new_text
                    changed = True
                if target.get("verify_by") != new_verify:
                    target["verify_by"] = new_verify
                    changed = True
                if changed:
                    change_reason = row.get("change_reason") or row.get("reason") or reason
                    if old_text and old_text != target.get("text"):
                        history.append({
                            "kind": "assumption", "id": item_id, "text": old_text,
                            "outcome": "superseded", "reason": change_reason,
                            "replaced_by": target.get("text", ""), "issue_id": issue_id,
                            "superseded_in_version": self.version + 1,
                        })
                    target["source"] = "coordinator"
                    target["status"] = "unverified"
                    notes.append(f"assumption:{item_id}~")
        return result, notes, history

    def _apply_decision_updates(self, updates: list[dict[str, Any]], issue_id: str,
                                *, reason: str = "") -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
        result = deepcopy(self.decisions)
        notes: list[str] = []
        history: list[dict[str, Any]] = []
        for row in updates:
            action = row.get("action", "update")
            item_id = str(row.get("id") or "")
            if action == "add":
                item_id = item_id or self._next_id("BDEC", result)
                existing = next((item for item in result if item.get("id") == item_id), None)
                same_payload = any(
                    item.get("scope") == row["scope"]
                    and item.get("choice") == row["choice"]
                    and str(item.get("requirement_id") or "") == str(row.get("requirement_id") or "")
                    for item in result)
                if existing is not None:
                    if existing.get("scope") == row["scope"] and existing.get("choice") == row["choice"]:
                        continue
                    raise ContractError("DUPLICATE_DECISION", f"决定编号已存在：{item_id}", "decision_updates")
                if (row.get("scope") and row.get("choice") and same_payload):
                    continue
                result.append({
                    "id": item_id, "scope": row["scope"], "choice": row["choice"],
                    "reason": row["reason"], "policy": row.get("policy", "default"),
                    "decision_key": row.get("decision_key", ""),
                    "requirement_id": row.get("requirement_id", ""), "issue_id": issue_id,
                    "at": now_iso(),
                })
                notes.append(f"decision:{item_id}+")
                continue
            target = next((existing for existing in result if existing.get("id") == item_id), None)
            if target is None:
                raise ContractError("UNKNOWN_DECISION", f"不存在决定 {item_id}", "decision_updates")
            if action == "remove":
                result.remove(target)
                history.append({
                    "kind": "decision", "id": item_id,
                    "text": f"{target.get('scope', '')}：{target.get('choice', '')}",
                    "outcome": "removed", "reason": reason, "issue_id": issue_id,
                    "superseded_in_version": self.version + 1,
                })
                notes.append(f"decision:{item_id}-")
            elif action == "update":
                changed = False
                old_choice = target.get("choice", "")
                for key in ("scope", "choice", "reason", "policy"):
                    value = row.get(key, target.get(key, ""))
                    if target.get(key) != value:
                        target[key] = value
                        changed = True
                for key in ("decision_key", "requirement_id"):
                    value = str(row.get(key) or "").strip() or target.get(key, "")
                    if target.get(key) != value:
                        target[key] = value
                        changed = True
                if changed:
                    change_reason = row.get("change_reason") or row.get("reason") or reason
                    if old_choice and old_choice != target.get("choice"):
                        history.append({
                            "kind": "decision", "id": item_id,
                            "text": f"{target.get('scope', '')}：{old_choice}",
                            "outcome": "superseded", "reason": change_reason,
                            "replaced_by": target.get("choice", ""), "issue_id": issue_id,
                            "superseded_in_version": self.version + 1,
                        })
                    target["issue_id"] = issue_id
                    target["at"] = now_iso()
                    notes.append(f"decision:{item_id}~")
        return result, notes, history

    def apply_revisions(self, revisions: list[dict[str, Any]], *, round_no: int) -> dict[str, Any]:
        self.ensure_issue_targets()
        applied: list[str] = []
        rejected: list[dict[str, Any]] = []
        pending: list[str] = []
        touched_keys: set[str] = set()
        batch_version = self.version
        batch_hash = self.hash
        batch_requirements = {row["id"]: deepcopy(row) for row in self.requirements}
        batch_product = deepcopy(self.product or {})
        batch_assumptions = deepcopy(self.assumptions)
        batch_decisions = deepcopy(self.decisions)
        batch_decision_table = deepcopy(self.decision_table)
        batch_records: list[dict[str, Any]] = []
        # requirement_changes 与按所属需求绑定的验收变更展开为内部子修订；同一原子组全部成功或整体回滚。
        expanded_revisions: list[dict[str, Any]] = []
        for row in revisions:
            raw_req_changes = row.get("requirement_changes") or {}
            req_changes = deepcopy(raw_req_changes) if isinstance(raw_req_changes, dict) else {}
            row_rid = str(row.get("requirement_id") or "").strip()
            base_changes = row.get("changes") or {}
            if isinstance(base_changes, dict) and base_changes and row_rid and row_rid != "product":
                merged_fields = deepcopy(base_changes)
                for key, value in (req_changes.get(row_rid) or {}).items():
                    merged_fields.setdefault(key, value)
                req_changes[row_rid] = merged_fields
            acceptance_by_owner: dict[str, list[dict[str, Any]]] = {}
            for op in row.get("acceptance_changes") or []:
                if not isinstance(op, dict):
                    continue
                owner = str(op.get("requirement_id") or "").strip()
                if not owner:
                    owner = str(row.get("acceptance_requirement_id") or "").strip()
                if not owner and row_rid and row_rid != "product":
                    owner = row_rid
                if not owner:
                    continue
                acceptance_by_owner.setdefault(owner, []).append(op)
            acceptance_owners = list(acceptance_by_owner)
            needs_split = bool(req_changes) or len(acceptance_owners) > 1 or bool(
                acceptance_owners and row_rid and row_rid != "product"
                and acceptance_owners[0] != row_rid)
            if not needs_split:
                if len(acceptance_owners) == 1:
                    row["acceptance_requirement_id"] = acceptance_owners[0]
                    for op in row.get("acceptance_changes") or []:
                        if isinstance(op, dict) and not op.get("requirement_id"):
                            op["requirement_id"] = acceptance_owners[0]
                expanded_revisions.append(row)
                continue
            req_changes = deepcopy(req_changes)
            atomic_key = f"reqchanges:{row.get('issue_id')}:{id(row)}"
            issue_ref = next((item for item in self.issues
                              if str(item.get("id")) == str(row.get("issue_id"))), {})
            issue_targets = [str(ref) for ref in (issue_ref.get("target_refs") or []) if str(ref)]
            covered_rids = {str(rid) for rid in req_changes} | set(acceptance_owners)
            nonreq_changed = any(row.get(key) for key in (
                "product_changes", "assumption_updates", "decision_updates",
                "decision_table"))
            ordered_rids: list[str] = []
            for rid in [*req_changes.keys(), *acceptance_owners]:
                rid_text = str(rid)
                if rid_text not in ordered_rids:
                    ordered_rids.append(rid_text)
            first = True
            for target_rid in ordered_rids:
                sub = deepcopy(row)
                sub.pop("requirement_changes", None)
                sub["requirement_id"] = target_rid
                fields_map = req_changes.get(target_rid)
                sub["changes"] = deepcopy(fields_map) if isinstance(fields_map, dict) else {}
                target_ops = acceptance_by_owner.get(target_rid) or []
                if target_ops:
                    sub["acceptance_changes"] = deepcopy(target_ops)
                    sub["acceptance_requirement_id"] = target_rid
                    if row.get("acceptance_mapping"):
                        sub["acceptance_mapping"] = deepcopy(row.get("acceptance_mapping") or [])
                    else:
                        sub.pop("acceptance_mapping", None)
                else:
                    sub.pop("acceptance_changes", None)
                    sub.pop("acceptance_mapping", None)
                    sub["acceptance_requirement_id"] = ""
                if not first:
                    for key in ("product_changes", "assumption_updates",
                                "decision_updates", "decision_table",
                                "conditions", "new_requirement"):
                        sub.pop(key, None)
                existing_unchanged = list(sub.get("unchanged_refs") or [])
                existing_refs = {str(item.get("ref")) for item in existing_unchanged
                                 if isinstance(item, dict)}
                for ref in issue_targets:
                    base = ref.split(".", 1)[0]
                    covered_by_sibling = (
                        base in covered_rids and base != target_rid
                        and base != "product" and not ref.startswith(("product.", "decision_table."))
                    )
                    covered_by_nonreq = (not first and nonreq_changed
                                         and ref.startswith(("product", "decision_table", "ASM-", "BDEC-")))
                    if (covered_by_sibling or covered_by_nonreq) and ref not in existing_refs:
                        existing_unchanged.append({
                            "ref": ref,
                            "reason": "由同一修订的 requirement_changes 一并修改"})
                        existing_refs.add(ref)
                sub["unchanged_refs"] = existing_unchanged
                sub["_atomic_group"] = atomic_key
                expanded_revisions.append(sub)
                first = False
        revisions = expanded_revisions

        def _planned_refs(row: dict[str, Any]) -> set[str]:
            refs: set[str] = set()
            issue_ref = next((item for item in self.issues
                              if str(item.get("id")) == str(row.get("issue_id"))), {})
            req_id = str(row.get("requirement_id") or "")
            if not req_id and issue_ref.get("requirement_id") != "product":
                req_id = str(issue_ref.get("requirement_id") or "")
            req_changes = dict(row.get("changes") or {})
            product_changes = dict(row.get("product_changes") or {})
            if req_id == "product" and req_changes:
                product_changes.update(req_changes)
                req_changes = {}
            for key in req_changes:
                if req_id:
                    refs.add(f"{req_id}.{key}")
            for key in product_changes:
                refs.add("product")
                refs.add(f"product.{key}")
                if key == "delivery_contract":
                    refs.add("product.delivery_contract")
            for key in (row.get("decision_table") or {}):
                refs.add(f"decision_table.{key}")
            for item in row.get("assumption_updates") or []:
                if isinstance(item, dict) and item.get("id"):
                    aid = str(item.get("id"))
                    refs.add(aid)
                    refs.add(f"ASM-{aid}")
                    refs.add(f"ASM:{aid}")
            for item in row.get("decision_updates") or []:
                if isinstance(item, dict) and item.get("id"):
                    did = str(item.get("id"))
                    refs.add(did)
                    refs.add(f"BDEC-{did}")
                    refs.add(f"BDEC:{did}")
            if row.get("acceptance_changes"):
                acceptance_rids: list[str] = []
                for item in row.get("acceptance_changes") or []:
                    if isinstance(item, dict):
                        item_rid = str(item.get("requirement_id") or "").strip()
                        if item_rid and item_rid != "product" and item_rid not in acceptance_rids:
                            acceptance_rids.append(item_rid)
                if not acceptance_rids:
                    explicit_rid = str(row.get("acceptance_requirement_id") or "").strip()
                    if not explicit_rid and req_id and req_id != "product":
                        explicit_rid = req_id
                    if explicit_rid and explicit_rid != "product":
                        acceptance_rids.append(explicit_rid)
                for target_rid in acceptance_rids:
                    refs.add(f"{target_rid}.acceptance")
                if not acceptance_rids:
                    refs.update(str(ref) for ref in (issue_ref.get("target_refs") or [])
                                if str(ref).endswith(".acceptance"))
            return refs

        def _planned_covers(ref: str, planned: set[str]) -> bool:
            if ref in planned or ref.split(".", 1)[0] in planned:
                return True
            if ref.startswith(("ASM-", "ASM:")):
                aid = ref.split(".", 1)[0].split(":", 1)[-1]
                return any(aid in item for item in planned)
            if ref.startswith(("BDEC-", "BDEC:")):
                did = ref.split(".", 1)[0].split(":", 1)[-1]
                return any(did in item for item in planned)
            return False

        # 同一问题组在本次提交中的多条修订共用一个原子组：整组一起提交或整体回滚，
        # 覆盖判断按整组最终差异进行，同组其他条已修改的目标字段不再算遗漏。
        for row in revisions:
            issue_ref = next((item for item in self.issues
                              if str(item.get("id")) == str(row.get("issue_id"))), None)
            group = self.group_for_issue(str(issue_ref.get("id"))) if issue_ref else None
            group_key = str((group or {}).get("id") or row.get("issue_id") or "")
            row["_atomic_group"] = f"group:{group_key}"
        group_order: dict[str, int] = {}
        for index, row in enumerate(revisions):
            group_order.setdefault(str(row.get("_atomic_group")), index)
        revisions.sort(key=lambda row: group_order[str(row.get("_atomic_group"))])
        group_planned: dict[str, list[tuple[int, set[str]]]] = {}
        planned_by_row: dict[int, set[str]] = {}
        for row in revisions:
            refs = _planned_refs(row)
            planned_by_row[id(row)] = refs
            group_planned.setdefault(str(row.get("_atomic_group")), []).append((id(row), refs))
        sibling_planned: dict[int, set[str]] = {}
        for entries in group_planned.values():
            for row_id, _refs in entries:
                combined: set[str] = set()
                for other_id, other_refs in entries:
                    if other_id != row_id:
                        combined.update(other_refs)
                sibling_planned[row_id] = combined

        atomic_snapshots: dict[str, dict[str, Any]] = {}
        atomic_meta: dict[str, dict[str, Any]] = {}
        failed_atomic: set[str] = set()

        def _rollback_atomic(atomic_key: str, current_detail: dict[str, Any]) -> None:
            snapshot = atomic_snapshots.pop(atomic_key, None)
            meta = atomic_meta.pop(atomic_key, None)
            if snapshot is None or meta is None:
                return
            failed_atomic.add(atomic_key)
            no_prior_commit = (
                meta["applied_index"] == len(applied)
                and meta["pending_index"] == len(pending)
                and meta["record_index"] == len(batch_records))
            removed_ids = list(applied[meta["applied_index"]:])
            del applied[meta["applied_index"]:]
            del pending[meta["pending_index"]:]
            del batch_records[meta["record_index"]:]
            touched_keys.clear()
            touched_keys.update(meta["touched"])
            if no_prior_commit:
                # 首个修订即失败时只恢复该问题字段，避免替换 __dict__ 中断调用方已持有的对象引用。
                failed_id = str(current_detail.get("issue_id") or "")
                prior = next((row for row in (snapshot.get("issues") or [])
                              if str(row.get("id") or "") == failed_id), None)
                current_issue = next((row for row in self.issues
                                      if str(row.get("id") or "") == failed_id), None)
                if prior is not None and current_issue is not None:
                    current_issue.clear()
                    current_issue.update(deepcopy(prior))
            else:
                self.__dict__.update(deepcopy(snapshot))
            for prev_issue_id in removed_ids:
                rejected.append({
                    "issue_id": prev_issue_id,
                    "reason": "同组修订原子应用失败，已回滚",
                    "code": "ATOMIC_ROLLBACK", "path": "requirement_changes",
                    "field": "requirement_changes",
                    "baseline_version": batch_version, "baseline_hash": batch_hash,
                })
            rejected.append(current_detail)

        for row in revisions:
            atomic_key = row.get("_atomic_group")
            if atomic_key in failed_atomic:
                continue
            if atomic_key and atomic_key not in atomic_snapshots:
                atomic_snapshots[atomic_key] = deepcopy(self.__dict__)
                atomic_meta[atomic_key] = {
                    "applied_index": len(applied), "pending_index": len(pending),
                    "record_index": len(batch_records), "touched": set(touched_keys),
                    "changed": set(),
                }
            try:
                issue = self.issue(row["issue_id"])
            except ContractError:
                continue
            issue_status = str(issue.get("status") or "")
            grouped_in_same_atomic = bool(
                issue_status == "grouped" and atomic_key
                and str(issue.get("group_id") or "") == str(atomic_key).split(":", 1)[-1])
            if issue_status not in {"open", "pending_verification"} and not grouped_in_same_atomic:
                continue
            action = row["action"]
            reason = row["reason"]
            policy = row["policy"]
            req_id = row.get("requirement_id") or (
                "" if issue["requirement_id"] == "product" else issue["requirement_id"])
            if action == "block":
                issue["status"] = "blocked"
                issue["resolution"] = {"detail": reason, "policy": policy}
                self.add_decision(scope=f"问题 {issue['id']}", choice="停止并等待前提落实",
                                  reason=reason, policy="blocked", issue_id=issue["id"],
                                  requirement_id=req_id)
                continue
            if action == "defer":
                if issue.get("blocking"):
                    rejected.append({
                        "issue_id": issue["id"], "reason": "阻断问题不能仅以延期关闭",
                        "code": "BLOCKING_DEFER", "path": "action",
                        "field": "action", "allowed": ["accept", "refute", "block"],
                        "baseline_version": batch_version, "baseline_hash": batch_hash,
                    })
                    issue["last_rejection"] = "阻断问题不能仅以延期关闭"
                    continue
                issue["status"] = "deferred"
                issue["closed_version"] = self.version
                issue["closed_hash"] = self.hash
                issue["resolution"] = {"detail": reason, "policy": policy}
                self.add_decision(scope=f"问题 {issue['id']}", choice="移出本版范围",
                                  reason=reason, policy=policy, issue_id=issue["id"],
                                  requirement_id=req_id)
                for condition in row.get("conditions") or []:
                    self._add_condition(condition, requirement_id=req_id, issue_id=issue["id"])
                continue
            if action == "refute":
                record = self._new_revision(issue, action="refute", requirement_id=req_id,
                                            reason=reason, policy=policy, changed_fields=[])
                issue["revision_id"] = record["id"]
                issue["status"] = "pending_verification"
                self.add_decision(scope=f"问题 {issue['id']}", choice="反驳并提交复核",
                                  reason=reason, policy=policy, issue_id=issue["id"],
                                  requirement_id=req_id)
                pending.append(issue["id"])
                continue

            # accept：所有实体修改先在副本上校验和计算，成功后再一次性提交。
            changes = dict(row.get("changes") or {})
            new_requirement = row.get("new_requirement")
            product_changes = dict(row.get("product_changes") or {})
            expected_delivery_patch: dict[str, Any] = {}
            if req_id == "product" and changes:
                product_changes.update(changes)
                changes = {}
            if (row.get("acceptance_changes") and not changes and req_id
                    and req_id != "product" and not new_requirement):
                try:
                    changes = {"acceptance": list(self.requirement(req_id).get("acceptance") or [])}
                except ContractError:
                    pass
            if not (changes or new_requirement or product_changes
                    or row.get("assumption_updates") or row.get("decision_updates")
                    or row.get("decision_table") or row.get("conditions")
                    or row.get("acceptance_changes")):
                detail = {
                    "issue_id": issue["id"], "reason": "接受异议但没有修改当前需求稿",
                    "code": "NO_CHANGE", "path": "changes", "field": "changes",
                    "allowed": list(REQUIREMENT_FIELDS) + list(PRODUCT_FIELDS),
                    "baseline_version": batch_version, "baseline_hash": batch_hash,
                }
                issue["last_rejection"] = "接受异议但没有修改当前需求稿，问题保持打开"
                if atomic_key:
                    _rollback_atomic(atomic_key, detail)
                else:
                    rejected.append(detail)
                continue

            old_version, old_hash = batch_version, batch_hash
            try:
                req_before = req_after = None
                req_batch_before = None
                req_index = None
                req_changes: dict[str, Any] = {}
                if new_requirement:
                    candidate = deepcopy(new_requirement)
                    candidate["id"] = self.next_requirement_id()
                    candidate = normalize_requirement(candidate, req_id=candidate["id"],
                                                      index=len(self.requirements))
                    req_after = candidate
                    req_id = candidate["id"]
                elif changes:
                    if not req_id:
                        raise ContractError("MISSING_REQUIREMENT", "修改未指定目标需求", "requirement_id")
                    target = self.requirement(req_id)
                    req_index = self.requirements.index(target)
                    req_before = normalize_requirement(target, req_id=req_id, index=req_index)
                    req_batch_before = batch_requirements.get(req_id, req_before)
                    req_changes = {key: _normalize_change_value(key, value)
                                   for key, value in changes.items()
                                   if key != "acceptance"}
                    updated = deepcopy(req_before)
                    for key, value in req_changes.items():
                        updated[key] = value
                    if "acceptance" in changes:
                        new_acceptance = list(_normalize_change_value(
                            "acceptance", changes.get("acceptance")))
                        old_ids = acceptance_item_ids(req_before)
                        new_ids, history, seq = _reconcile_acceptance_ids(
                            req_before, list(req_before.get("acceptance") or []),
                            old_ids, new_acceptance, reason=reason, issue_id=issue["id"])
                        updated["acceptance"] = new_acceptance
                        updated["acceptance_ids"] = new_ids
                        updated["acceptance_id_seq"] = seq
                        updated["acceptance_history"] = history
                    acceptance_ops = row.get("acceptance_changes") or []
                    if acceptance_ops:
                        _apply_acceptance_changes(updated, acceptance_ops)
                        req_changes["acceptance"] = list(updated.get("acceptance") or [])
                    updated = normalize_requirement(updated, req_id=req_id, index=req_index)
                    req_after = updated

                if issue.get("gate_check") == "acceptance_decidable":
                    affected_id = issue["requirement_id"]
                    affected = (req_after if req_after is not None and req_after.get("id") == affected_id
                                else self.requirement(affected_id))
                    invalid = _invalid_acceptance_items(affected)
                    if not affected.get("acceptance") or invalid:
                        ids = "、".join(item["id"] for item in invalid)
                        raise ContractError(
                            "ACCEPTANCE_STILL_UNDECIDABLE",
                            f"验收仍不可判定：{ids or affected_id + ' 缺少验收'}。"
                            "请按原编号改写无效条目的动作和可观察预期。",
                            "acceptance_changes", expected="update existing invalid acceptance IDs",
                            detail={"invalid_acceptance": invalid})

                product_before = deepcopy(self.product or {})
                product_after = product_before
                if product_changes:
                    merged = deepcopy(product_before)
                    for key, value in product_changes.items():
                        if key in {"target_users", "scenarios", "platform", "launch_conditions"}:
                            incoming = _text_list(value, f"product_changes.{key}")
                            if incoming:
                                merged[key] = list(dict.fromkeys(
                                    [*(merged.get(key) or []), *incoming]))
                        elif key == "delivery_contract":
                            if not isinstance(value, dict):
                                raise ContractError("INVALID_FIELD", "delivery_contract 必须是对象",
                                                    "product_changes.delivery_contract")
                            base_contract = deepcopy(merged.get("delivery_contract") or {})
                            if not isinstance(base_contract, dict) or not base_contract:
                                raise ContractError(
                                    "MISSING_DELIVERY_CONTRACT",
                                    "修改 delivery_contract 前必须已有显式交付契约",
                                    "product_changes.delivery_contract")
                            incoming = deepcopy(value)
                            # 管理字段由程序维护；业务字段与字段级来源理由保留给规范化器校验。
                            internal = {"source", "declared_source", "reviewed",
                                        "review_status", "review"}
                            model_patch = {k: v for k, v in incoming.items()
                                           if k not in internal and k != "decisions"}
                            merged_contract = {**base_contract, **model_patch}
                            existing_decisions = {
                                str(row.get("field")): dict(row)
                                for row in base_contract.get("decisions") or []
                                if isinstance(row, dict) and row.get("field")
                            }
                            incoming_decisions = {
                                str(row.get("field")): row
                                for row in incoming.get("decisions") or []
                                if isinstance(row, dict) and row.get("field")
                            }
                            for field in DELIVERY_REQUIRED_FIELDS:
                                if field in model_patch:
                                    supplied = incoming_decisions.get(field)
                                    if supplied:
                                        existing_decisions[field] = {
                                            "field": field,
                                            "source": supplied.get("source") or "reviewed_default",
                                            "reason": supplied.get("reason") or (
                                                f"修订 {issue['id']} 显式修改交付字段 {field}，待当前版本审查确认"),
                                        }
                                    elif field in existing_decisions:
                                        existing_decisions[field] = {
                                            "field": field, "source": "reviewed_default",
                                            "reason": f"修订 {issue['id']} 变更交付字段 {field}，待当前版本审查确认",
                                        }
                            merged_contract["decisions"] = [
                                existing_decisions[field] for field in DELIVERY_REQUIRED_FIELDS
                                if field in existing_decisions
                            ]
                            for dead in internal | {"declared_source"}:
                                merged_contract.pop(dead, None)
                            merged["delivery_contract"] = merged_contract
                            expected_delivery_patch = {
                                field: _canonical_delivery_patch_value(field, model_patch[field])
                                for field in model_patch if field in DELIVERY_REQUIRED_FIELDS
                            }
                        elif key == "goal":
                            merged[key] = _text(value, "product_changes.goal")
                        elif key == "non_goals":
                            rows = deepcopy(value if isinstance(value, list) else [value])
                            existing = list(merged.get("non_goals") or [])
                            seen = {str(item.get("item") or item) for item in existing
                                    if isinstance(item, (dict, str))}
                            for item_row in rows:
                                if isinstance(item_row, str):
                                    item, reason = item_row, "明确移出本版范围"
                                elif isinstance(item_row, dict):
                                    item = str(item_row.get("item") or item_row.get("text") or "").strip()
                                    reason = str(item_row.get("reason") or "明确移出本版范围").strip()
                                else:
                                    continue
                                if item and item not in seen:
                                    existing.append({"item": item, "reason": reason})
                                    seen.add(item)
                            merged["non_goals"] = existing
                    product_after = _normalize_product(
                        merged, self.idea,
                        user_text=" ".join([self.idea, *self.constraints]))
                    if expected_delivery_patch:
                        actual_contract = (product_after or {}).get("delivery_contract") or {}
                        diffs = {}
                        for field, expected in expected_delivery_patch.items():
                            actual = actual_contract.get(field)
                            if actual != expected:
                                diffs[field] = {"expected": expected, "actual": actual}
                        if diffs:
                            error = ContractError(
                                "PATCH_EFFECT_MISMATCH",
                                "修订补丁未按意图保留，程序不得改回原值："
                                + "；".join(f"{field} 期望 {row['expected']!r} 实际 {row['actual']!r}"
                                           for field, row in diffs.items()),
                                "product_changes.delivery_contract")
                            error.detail = diffs
                            raise error
                assumptions_after, assumption_notes, assumption_history = self._apply_assumption_updates(
                    row.get("assumption_updates") or [], issue_id=issue["id"], reason=reason)
                for update in row.get("decision_updates") or []:
                    ref = str(update.get("requirement_id") or "").strip()
                    if ref and ref != "product" and ref not in {r["id"] for r in self.requirements} \
                            and ref != req_id:
                        raise ContractError("UNKNOWN_REQUIREMENT",
                                            f"决定引用了不存在的需求 {ref}", "decision_updates")
                decisions_after, decision_notes, decision_history = self._apply_decision_updates(
                    row.get("decision_updates") or [], issue["id"], reason=reason)
                decision_table_before = deepcopy(self.decision_table)
                decision_table_after = deepcopy(self.decision_table)
                table_history: list[dict[str, Any]] = []
                for key, value in (row.get("decision_table") or {}).items():
                    key = str(key)
                    if key in decision_table_after and decision_table_before.get(key) != str(value):
                        table_history.append({
                            "kind": "decision_table", "key": key,
                            "text": str(decision_table_before.get(key) or ""),
                            "outcome": "superseded", "reason": reason,
                            "replaced_by": str(value).strip(), "issue_id": issue["id"],
                            "superseded_in_version": self.version + 1,
                        })
                    decision_table_after[key] = _text(value, f"decision_table.{key}")
                table_notes = [f"decision_table:{key}" for key in decision_table_after
                               if decision_table_before.get(key) != decision_table_after[key]]

                changed_fields: list[str] = []
                current_changed_fields: list[str] = []
                if new_requirement:
                    changed_fields.append("new_requirement")
                    current_changed_fields.append("new_requirement")
                if req_before is not None and req_after is not None:
                    req_fields = [key for key in REQUIRED_CHANGE_FIELDS
                                  if req_before.get(key) != req_after.get(key)]
                    current_changed_fields.extend(req_fields)
                    if req_fields:
                        changed_fields.extend(req_fields)
                    elif req_batch_before is not None:
                        changed_fields.extend(
                            key for key in REQUIRED_CHANGE_FIELDS
                            if req_batch_before.get(key) != req_after.get(key))
                if product_after != product_before:
                    product_fields = [key for key in PRODUCT_FIELDS
                                      if product_before.get(key) != product_after.get(key)]
                    current_changed_fields.extend(f"product:{key}" for key in product_fields)
                    changed_fields.extend(f"product:{key}" for key in product_fields)
                elif product_after != batch_product:
                    changed_fields.extend(
                        f"product:{key}" for key in PRODUCT_FIELDS
                        if batch_product.get(key) != product_after.get(key))
                changed_fields.extend(assumption_notes + decision_notes + table_notes)
                current_changed_fields.extend(assumption_notes + decision_notes + table_notes)
                if decision_table_after != decision_table_before:
                    current_changed_fields.extend(
                        f"decision_table:{key}" for key in decision_table_after
                        if decision_table_before.get(key) != decision_table_after.get(key))
                elif decision_table_after != batch_decision_table:
                    changed_fields.extend(
                        f"decision_table:{key}" for key in decision_table_after
                        if batch_decision_table.get(key) != decision_table_after.get(key))
                if row.get("conditions"):
                    changed_fields.extend("condition" for _ in row.get("conditions") or [])
                    current_changed_fields.extend("condition" for _ in row.get("conditions") or [])
                if not current_changed_fields and not changed_fields:
                    if (assumptions_after != batch_assumptions
                            or decisions_after != batch_decisions
                            or decision_table_after != batch_decision_table
                            or product_after != batch_product):
                        changed_fields = ["covered_by_batch"]
                if not current_changed_fields and not changed_fields:
                    raise ContractError("NO_CHANGE", "修改前后没有实际变化", "revisions")
                # 补丁必须覆盖问题关联的目标引用；未变化的引用须逐项说明仍一致的依据。
                target_path = self.issue_target_path(issue)
                target_refs: list[str] = []
                for ref in [*(issue.get("target_refs") or []), *(row.get("target_refs") or []),
                            *([target_path] if target_path else [])]:
                    text_ref = str(ref or "").strip()
                    if text_ref and text_ref not in target_refs:
                        target_refs.append(text_ref)
                if not target_refs and issue.get("kind") == "behavior_conflict":
                    for ref in (issue.get("left_ref"), issue.get("right_ref")):
                        if ref and str(ref) not in target_refs:
                            target_refs.append(str(ref))
                # 只有字段级或行为引用才参与目标生效检查；裸需求编号作为旧问题兼容不强行拦截。
                target_refs = [ref for ref in target_refs if "." in ref or ":" in ref]

                def _after_value(ref: str) -> Any:
                    if ref.startswith("product."):
                        current: Any = product_after
                        for part in ref.split(".")[1:]:
                            if isinstance(current, dict) and part in current:
                                current = current[part]
                            else:
                                return None
                        return current
                    if ref == "product":
                        return product_after
                    if ref.startswith("R-"):
                        target_req_id, _, target_field = ref.partition(".")
                        if new_requirement and req_after is not None:
                            after_row = req_after
                        elif req_after is not None and req_id == target_req_id:
                            after_row = req_after
                        else:
                            after_row = next((row for row in self.requirements
                                              if row.get("id") == target_req_id), None)
                        return (after_row or {}).get(target_field) if target_field else after_row
                    if ref.startswith("decision_table."):
                        return decision_table_after.get(ref.split(".", 1)[1])
                    if ref.startswith(("BDEC:", "BDEC-")):
                        body = ref.split(":", 1)[1] if ref.startswith("BDEC:") else ref
                        decision_ref, _, decision_field = body.partition(".")
                        target_decision = next((row for row in decisions_after
                                                if row.get("id") == decision_ref), None)
                        return ((target_decision or {}).get(decision_field)
                                if decision_field else target_decision)
                    if ref.startswith(("ASM:", "ASM-")):
                        body = ref.split(":", 1)[1] if ref.startswith("ASM:") else ref
                        asm_ref, _, asm_field = body.partition(".")
                        target_asm = next((row for row in assumptions_after
                                           if row.get("id") == asm_ref), None)
                        return ((target_asm or {}).get(asm_field)
                                if asm_field else target_asm)
                    return self._read_target_path(ref)

                unchanged_reasons = {
                    str(item.get("ref")): str(item.get("reason") or "").strip()
                    for item in (row.get("unchanged_refs") or [])
                    if isinstance(item, dict) and item.get("ref")
                }
                checked_refs: dict[str, dict[str, Any]] = {}
                missing_unchanged: list[str] = []
                changed_any = False
                row_siblings = sibling_planned.get(id(row), set())
                for ref in target_refs:
                    before_value = self._read_target_path(ref)
                    after_value = _after_value(ref)
                    if before_value is None and after_value is None:
                        continue
                    changed = before_value != after_value
                    covered_by_sibling = _planned_covers(ref, row_siblings)
                    reason_text = unchanged_reasons.get(ref, "")
                    if changed or covered_by_sibling:
                        changed_any = changed_any or changed or covered_by_sibling
                    elif ref in unchanged_reasons and reason_text:
                        pass
                    else:
                        missing_unchanged.append(ref)
                    if covered_by_sibling and not reason_text:
                        reason_text = "由同一问题组的其他有效修订一并修改，交实际复核确认"
                    checked_refs[ref] = {
                        "before": deepcopy(before_value), "after": deepcopy(after_value),
                        "changed": changed,
                        "covered_by_sibling": covered_by_sibling,
                        "consistent_reason": reason_text,
                    }
                if checked_refs and not changed_any:
                    primary_ref = target_refs[0] if target_refs else (target_path or "target_refs")
                    primary = checked_refs.get(primary_ref) or next(iter(checked_refs.values()))
                    raise ContractError(
                        "PATCH_EFFECT_MISMATCH",
                        f"修订声称修复问题，但目标字段 {primary_ref} 没有任何有效变化；"
                        "只追加 acceptance、reason、决定或条件不算完成修订",
                        primary_ref,
                        expected="至少一个目标引用发生有效变化",
                        actual_type="unchanged",
                        value=deepcopy(checked_refs),
                        detail={"target_path": primary_ref,
                                "target_refs": target_refs,
                                "before": deepcopy(primary.get("before")),
                                "after": deepcopy(primary.get("after")),
                                "refs": checked_refs,
                                "counterexample": issue.get("counterexample", ""),
                                "changed_fields": list(changed_fields)})
                if missing_unchanged:
                    primary_ref = missing_unchanged[0]
                    primary = checked_refs.get(primary_ref) or {}
                    raise ContractError(
                        "PATCH_EFFECT_MISMATCH",
                        "修订未覆盖关联目标引用且未说明仍一致依据：" + "、".join(missing_unchanged[:4]),
                        primary_ref,
                        expected="修改引用或提供 unchanged_refs 依据",
                        actual_type="unchanged",
                        value=missing_unchanged,
                        detail={"target_path": primary_ref,
                                "target_refs": target_refs,
                                "before": deepcopy(primary.get("before")),
                                "after": deepcopy(primary.get("after")),
                                "missing_refs": missing_unchanged,
                                "refs": checked_refs,
                                "counterexample": issue.get("counterexample", "")})
                if req_before is not None and req_after is not None:
                    if req_before.get("acceptance") and not req_after.get("acceptance"):
                        raise ContractError("ACCEPTANCE_REMOVED",
                                            "修订不能删除需求的原有验收条件", "changes.acceptance")
                    coverage = _acceptance_coverage_problem(
                        list(req_before.get("acceptance") or []),
                        list(req_after.get("acceptance") or []), row,
                        before_ids=list(req_before.get("acceptance_ids") or []),
                        after_ids=list(req_after.get("acceptance_ids") or []),
                        issue=issue, constraints=list(self.constraints or []),
                        requirement_id=str(req_before.get("id") or ""))
                    if coverage is not None:
                        raise ContractError("ACCEPTANCE_COVERAGE_LOST",
                                            coverage["message"], "changes.acceptance",
                                            expected="保留原验收覆盖或显式提供 acceptance_mapping",
                                            actual_type="list", value=coverage,
                                            detail=coverage)
                    for key in ("actors", "trigger", "normal_flow", "exceptions"):
                        if req_before.get(key) and not req_after.get(key):
                            raise ContractError("CORE_FIELD_REMOVED",
                                                f"修订不能清空核心字段 {key}", f"changes.{key}")
                    reverted = {}
                    for key, value in req_changes.items():
                        expected = _normalize_requirement_refs(
                            _normalize_change_value(key, value))
                        actual = req_after.get(key)
                        if actual != expected and actual == req_before.get(key):
                            reverted[key] = {"expected": expected, "actual": actual}
                    if reverted:
                        error = ContractError(
                            "PATCH_EFFECT_MISMATCH",
                            "修订补丁被规范化改回原值：" + "、".join(sorted(reverted)),
                            "changes")
                        error.detail = reverted
                        raise error

                # 同一字段/实体在本轮被改成不同值时拒绝；完全相同的重复修改视为幂等。
                keys_for_revision: list[str] = []
                if new_requirement:
                    keys_for_revision.append(f"new:{req_after['id']}")
                if req_before is not None and req_after is not None:
                    for field_name in REQUIRED_CHANGE_FIELDS:
                        if req_before.get(field_name) != req_after.get(field_name):
                            keys_for_revision.append(f"req:{req_id}:{field_name}")
                if product_before != product_after:
                    for field_name in PRODUCT_FIELDS:
                        if product_before.get(field_name) != product_after.get(field_name):
                            keys_for_revision.append(f"product:{field_name}")
                for note in assumption_notes:
                    keys_for_revision.append("assumption:" + note.split(":", 1)[1].rstrip("+-~"))
                for note in decision_notes:
                    keys_for_revision.append("decision:" + note.split(":", 1)[1].rstrip("+-~"))
                for key in decision_table_after:
                    if decision_table_before.get(key) != decision_table_after.get(key):
                        keys_for_revision.append(f"decision_table:{key}")
                overlap = [key for key in keys_for_revision if key in touched_keys]
                if overlap:
                    raise ContractError("CONFLICTING_REVISION",
                                        f"同一字段被本轮其他修订改成不同值：{overlap[0]}", "revisions")
                # 冲突检查前先把本轮字段占用登记；失败会在外层 rejected，不影响已提交内容。

                delivery_target = (
                    str(issue.get("field") or "") == "delivery_contract"
                    or any(str(ref) == "product.delivery_contract"
                           or str(ref).startswith("product.delivery_contract.")
                           for ref in target_refs))
                if delivery_target:
                    before_contract = (product_before or {}).get("delivery_contract") or {}
                    after_contract = (product_after or {}).get("delivery_contract") or {}
                    changed_by_sibling = bool(
                        atomic_key
                        and "product.delivery_contract" in atomic_meta.get(atomic_key, {}).get("changed", set()))
                    if (not after_contract or after_contract == before_contract) and not changed_by_sibling:
                        raise ContractError(
                            "PATCH_EFFECT_MISMATCH",
                            "原问题目标 product.delivery_contract 没有发生实际变化；"
                            "仅增加理由、决定或条件不算完成修订",
                            "product_changes.delivery_contract")
                if (issue.get("field") in {"condition", "precondition"}
                        and not (changes or new_requirement or product_changes)):
                    raise ContractError(
                        "PATCH_EFFECT_MISMATCH",
                        "条件类问题必须落实实际字段变化，不能只增加理由或决定记录",
                        "changes")
                # 文字相关性只产生候选证据，不能直接拒绝已结构化修订或覆盖契约；
                # 硬约束是否被违反由独立复核角色针对具体条目判定。
                conflict_parts = [_change_text(req_changes)]
                if new_requirement:
                    conflict_parts += [str(new_requirement.get(key) or "") for key in
                                       ("name", "text", "user_goal", "trigger")]
                    conflict_parts += [" ".join(new_requirement.get(key) or []) for key in
                                       ("normal_flow", "rules", "exceptions")]
                if product_changes:
                    conflict_parts.append(_change_text(product_changes))
                for update in row.get("assumption_updates") or []:
                    conflict_parts.append(str(update.get("text") or ""))
                for update in row.get("decision_updates") or []:
                    conflict_parts.append(str(update.get("choice") or "") + " " + str(update.get("scope") or ""))
                # 原子提交
                if new_requirement:
                    self.requirements.append(req_after)
                elif req_before is not None and req_after is not None:
                    self.requirements[req_index] = req_after
                self.product = product_after
                self.assumptions = assumptions_after
                self.decisions = decisions_after
                self.decision_table = decision_table_after
                self.history_suggestions.extend(
                    [*assumption_history, *decision_history, *table_history])
                for condition in row.get("conditions") or []:
                    self._add_condition(condition, requirement_id=req_id, issue_id=issue["id"])
                touched_keys.update(keys_for_revision)
                if atomic_key:
                    changed_refs = atomic_meta.get(atomic_key, {}).setdefault("changed", set())
                    if ((product_after or {}).get("delivery_contract")
                            != (product_before or {}).get("delivery_contract")):
                        changed_refs.add("product.delivery_contract")
                    if req_after is not None and req_before != req_after and req_id:
                        for key in ("acceptance", "trigger", "normal_flow", "rules",
                                    "exceptions", "preconditions"):
                            if req_before.get(key) != req_after.get(key):
                                changed_refs.add(f"{req_id}.{key}")
                record_before = req_batch_before if req_batch_before is not None else req_before
                acceptance_control = None
                acceptance_review = row.get("acceptance_review") or {}
                acceptance_approved = (
                    isinstance(acceptance_review, dict)
                    and acceptance_review.get("verified") is True
                    and str(acceptance_review.get("reviewer") or "") in REQUIRED_REVIEW_ROLES)
                if (req_before is not None and req_after is not None
                        and list(req_before.get("acceptance") or []) != list(req_after.get("acceptance") or [])
                        and not acceptance_approved):
                    acceptance_control = {
                        "source_issue": issue["id"],
                        "source_kind": issue.get("kind") or "",
                        "human_authorized": bool(issue.get("human_authorized")
                                                 or issue.get("kind") == "change_request"),
                        "rule_status": issue.get("rule_status") or issue.get("kind"),
                        "mapping": deepcopy(row.get("acceptance_mapping") or []),
                        "acceptance_changes": deepcopy(row.get("acceptance_changes") or []),
                        "before": list(req_before.get("acceptance") or []),
                        "after": list(req_after.get("acceptance") or []),
                        "before_ids": list(req_before.get("acceptance_ids") or []),
                        "after_ids": list(req_after.get("acceptance_ids") or []),
                        "pending_independent_review": True,
                    }
                revision_extra = {
                    "product_before": (batch_product if product_after != product_before else product_before)
                    if product_after != batch_product else None,
                    "product_after": product_after if product_after != batch_product else None,
                    "assumption_updates": deepcopy(row.get("assumption_updates") or []),
                    "decision_updates": deepcopy(row.get("decision_updates") or []),
                    "decision_table": deepcopy(row.get("decision_table") or {}),
                    "patch_target": ("product.delivery_contract"
                                     if product_changes.get("delivery_contract") is not None
                                     else (f"requirement:{req_id}" if req_before is not None or new_requirement
                                           else "product")),
                    "expected_patch": deepcopy(expected_delivery_patch or req_changes or {
                        "product_changes": list(product_changes)}),
                }
                if acceptance_control:
                    revision_extra["acceptance_control"] = acceptance_control
                record = self._new_revision(
                    issue, action="accept", requirement_id=req_id, reason=reason,
                    policy=policy, changed_fields=changed_fields,
                    before=record_before, after=req_after, version_before=old_version,
                    hash_before=old_hash,
                    extra=revision_extra)
                batch_records.append(record)
                issue["revision_id"] = record["id"]
                issue["guidance"] = {
                    "target_refs": list(target_refs),
                    "proposed_resolution": str(row.get("proposed_resolution") or reason),
                    "verification": str(row.get("verification") or issue.get("verification") or ""),
                    "requirement_refs": list(row.get("requirement_refs") or
                                             issue.get("requirement_refs") or
                                             [issue.get("requirement_id") or ""]),
                    "unchanged_refs": deepcopy(row.get("unchanged_refs") or []),
                    "revision_id": record["id"],
                    "baseline_version": self.version + 1,
                }
                if acceptance_control:
                    issue["guidance"]["acceptance_review_required"] = True
                issue["status"] = "pending_verification"
                group = self.group_for_issue(issue["id"])
                if group:
                    group["status"] = "pending_verification"
                    group["revision_id"] = record["id"]
                    group["primary_issue_id"] = issue["id"]
                    for member_id in group.get("issue_ids") or []:
                        if str(member_id) == str(issue["id"]):
                            continue
                        try:
                            member = self.issue(str(member_id))
                        except ContractError:
                            continue
                        if member.get("status") in {"open", "pending_verification"}:
                            member["status"] = "grouped"
                            member["group_id"] = group["id"]
                            member["group_primary_issue_id"] = issue["id"]
                            member["revision_id"] = record["id"]
                            member["resolution"] = None
                    record["group_id"] = group["id"]
                    record["covered_issue_ids"] = list(group.get("issue_ids") or [])
                if issue.get("kind") != "change_request":
                    self.add_decision(scope=f"问题 {issue['id']}", choice="接受并修订当前需求稿",
                                      reason=reason, policy=policy, issue_id=issue["id"],
                                      requirement_id=req_id)
                if issue["id"] not in applied:
                    applied.append(issue["id"])
                if issue["id"] not in pending:
                    pending.append(issue["id"])
            except ContractError as error:
                path = str(getattr(error, "path", "") or "")
                field_name = path.split(".")[-1] if path else ""
                detail = {
                    "issue_id": issue["id"], "reason": error.message,
                    "code": error.code, "path": path, "field": field_name,
                    "allowed": allowed_field_values(path, error.code),
                    "baseline_version": batch_version, "baseline_hash": batch_hash,
                }
                diff = getattr(error, "detail", None)
                if diff:
                    detail["diff"] = diff
                issue["last_rejection"] = error.message
                issue["last_rejection_detail"] = detail
                if atomic_key:
                    _rollback_atomic(atomic_key, detail)
                else:
                    rejected.append(detail)
                continue
        if applied:
            self.version = batch_version + 1
            for record in batch_records:
                record["baseline_version"] = self.version
            self.refresh_decision_issues()
            self.refresh_internal_conditions()
            self.sync_constraint_candidates()
            self.sync_behavior_candidates()
            self._record_review_scope(batch_records)
        return {"applied": applied, "rejected": rejected, "pending": pending,
                "changed": bool(applied)}

    def _candidate_target_hash(self, target_ref: str) -> str:
        if target_ref.startswith("R-"):
            row = next((item for item in self.requirements
                        if item.get("id") == target_ref), None)
            return content_hash(row) if row is not None else ""
        if target_ref.startswith("BDEC-"):
            row = next((item for item in self.decisions
                        if item.get("id") == target_ref), None)
            return content_hash(row) if row is not None else ""
        if target_ref.startswith("decision_table."):
            key = target_ref.split(".", 1)[1]
            return content_hash((self.decision_table or {}).get(key)) \
                if key in (self.decision_table or {}) else ""
        if target_ref == "constraints":
            return content_hash(self.constraints)
        product = self.product or {}
        return content_hash(product.get(target_ref)) if target_ref in product else ""

    def _behavior_statement(self, ref: str) -> dict[str, Any] | None:
        if ref.startswith("ASM-") or ref.startswith("ASM:"):
            asm_id = ref.split(":", 1)[-1] if ":" in ref else ref
            row = next((item for item in self.effective_assumptions()
                        if item.get("id") == asm_id), None)
            if row is None:
                return None
            return {"ref": f"ASM:{asm_id}", "text": str(row.get("text") or ""),
                    "condition": "assumption", "kind": "assumption", "id": asm_id,
                    "hash": content_hash(row)}
        if ref.startswith("BDEC:") or ref.startswith("BDEC-"):
            decision_id = ref.split(":", 1)[-1] if ":" in ref else ref
            row = next((item for item in self.decisions
                        if item.get("id") == decision_id), None)
            if row is None or row.get("satisfies") == "declined":
                return None
            condition = ""
            if str(row.get("decision_key") or "").strip():
                condition = f"key:{str(row.get('decision_key')).strip()}"
            elif str(row.get("scope") or "").strip():
                condition = "scope:" + re.sub(r"\s+", "", str(row.get("scope")))
            return {"ref": f"BDEC:{decision_id}", "text": str(row.get("choice") or ""),
                    "condition": condition, "kind": "decision", "id": decision_id,
                    "scope": re.sub(r"\s+", "", str(row.get("scope") or "")),
                    "decision_key": str(row.get("decision_key") or "").strip(),
                    "hash": content_hash(row)}
        if ref.startswith("decision_table."):
            key = ref.split(".", 1)[1]
            if key not in (self.decision_table or {}):
                return None
            value = str(self.decision_table.get(key) or "")
            if not value.strip():
                return None
            return {"ref": ref, "text": value, "condition": f"table:{key}",
                    "kind": "table", "id": key, "hash": content_hash(value)}
        return None

    @staticmethod
    def _behavior_condition_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
        """结构化条件下才直接判同条件；表格条目没有显式条件字段时只作候选。"""
        if "assumption" in {left.get("kind"), right.get("kind")}:
            other = right if left.get("kind") == "assumption" else left
            return other.get("kind") in {"decision", "table"}
        if left["kind"] == "decision" and right["kind"] == "decision":
            if left.get("decision_key") and right.get("decision_key") \
                    and left["decision_key"] == right["decision_key"]:
                return True
            if left.get("scope") and right.get("scope"):
                # 同一 scope 表示同一适用条件；决策键不同也不影响同条件判定。
                return left["scope"] == right["scope"]
            return False
        if {left["kind"], right["kind"]} == {"decision", "table"}:
            decision = left if left["kind"] == "decision" else right
            table = right if left["kind"] == "decision" else left
            if decision["condition"].startswith("key:"):
                return decision["condition"] == f"key:{table['id']}"
            # decision 只有 scope、表格只有 key 时无法证明同条件；不要靠主题重合推断。
            return False
        # 两个决策表条目没有显式适用条件字段：仅允许产生“待复核候选”，不直接认定冲突。
        return True

    @staticmethod
    def _behavior_pair_key(left_ref: str, right_ref: str) -> str:
        return "|".join(sorted([left_ref, right_ref]))

    def register_behavior_candidate(self, *, left: dict[str, Any], right: dict[str, Any],
                                    evidence: str, question: str) -> dict[str, Any]:
        pair_key = self._behavior_pair_key(left["ref"], right["ref"])
        target_hash = content_hash({
            left["ref"]: left["hash"], right["ref"]: right["hash"],
            "left_text": left["text"], "right_text": right["text"],
        })
        existing = next((row for row in self.constraint_review_candidates
                         if row.get("kind") == "behavior"
                         and row.get("pair_key") == pair_key), None)
        if existing is not None:
            if existing.get("target_hash") != target_hash:
                existing.setdefault("history", []).append({
                    "target_hash": existing.get("target_hash"),
                    "status": existing.get("status"), "verdict": existing.get("verdict"),
                    "reviews": deepcopy(existing.get("reviews") or []),
                    "invalidated_at": now_iso(), "reason": "行为冲突候选引用内容已修改",
                })
                existing.update({
                    "target_hash": target_hash,
                    "left_ref": left["ref"], "left_text": left["text"],
                    "left_hash": left["hash"], "right_ref": right["ref"],
                    "right_text": right["text"], "right_hash": right["hash"],
                    "evidence": evidence, "question": question,
                    "status": "open", "verdict": "", "conclusion": "",
                    "conclusion_evidence": "", "reviews": [], "issue_id": None,
                    "review_attempts": 0, "source_version": self.version,
                    "source_hash": self.hash,
                })
            else:
                existing["evidence"] = evidence or existing.get("evidence", "")
                existing["question"] = question or existing.get("question", "")
            return existing
        row = {
            "id": self._next_id("CAND", self.constraint_review_candidates, width=3),
            "kind": "behavior", "pair_key": pair_key,
            "left_ref": left["ref"], "left_text": left["text"][:600],
            "left_hash": left["hash"], "right_ref": right["ref"],
            "right_text": right["text"][:600], "right_hash": right["hash"],
            "target_ref": left["ref"], "target_hash": target_hash,
            "constraint": "", "candidate_text": (left["text"] + " || " + right["text"])[:600],
            "evidence": evidence, "subject": "", "assessment": "potential_conflict",
            "question": question, "suggested_target": f"{left['ref']} / {right['ref']}",
            "status": "open", "verdict": "", "conclusion": "",
            "conclusion_evidence": "", "reviews": [], "history": [],
            "issue_id": None, "review_attempts": 0,
            "source_version": self.version, "source_hash": self.hash,
            "created_at": now_iso(),
        }
        self.constraint_review_candidates.append(row)
        return row

    def sync_behavior_candidates(self) -> None:
        statements: list[dict[str, Any]] = []
        for row in self.decisions:
            if row.get("satisfies") == "declined":
                continue
            item = self._behavior_statement(f"BDEC:{row.get('id')}")
            if item and item["text"].strip():
                statements.append(item)
        for key in sorted((self.decision_table or {}).keys()):
            item = self._behavior_statement(f"decision_table.{key}")
            if item:
                statements.append(item)
        for row in self.effective_assumptions():
            asm_id = str(row.get("id") or "").strip()
            if not asm_id:
                continue
            item = self._behavior_statement(f"ASM:{asm_id}")
            if item and item["text"].strip():
                statements.append(item)
        active: set[str] = set()
        for index, left in enumerate(statements):
            for right in statements[index + 1:]:
                if left["ref"] == right["ref"]:
                    continue
                if not self._behavior_condition_match(left, right):
                    continue
                if not _mutually_exclusive(left["text"], right["text"]):
                    continue
                pair_key = self._behavior_pair_key(left["ref"], right["ref"])
                active.add(pair_key)
                current = next((row for row in self.constraint_review_candidates
                                if row.get("kind") == "behavior"
                                and row.get("pair_key") == pair_key), None)
                same_target = False
                if current is not None:
                    same_target = current.get("target_hash") == content_hash({
                        left["ref"]: left["hash"], right["ref"]: right["hash"],
                        "left_text": left["text"], "right_text": right["text"],
                    })
                    if same_target and current.get("status") in {
                            "consistent", "resolved", "compatible"}:
                        # 引用内容未变且已复核兼容，不重复生成或重复调用。
                        continue
                self.register_behavior_candidate(
                    left=left, right=right,
                    evidence=f"{left['ref']} 与 {right['ref']} 出现相反行为表述",
                    question=("双方是否描述同一适用条件下的同一行为？是真实矛盾、兼容补充，"
                              "还是信息不足？请给出双方原文证据及需要修改的字段。"),
                )
        for row in self.constraint_review_candidates:
            if row.get("kind") != "behavior":
                continue
            if row.get("status") in {"resolved", "compatible"}:
                continue
            if row.get("pair_key") in active:
                continue
            left = self._behavior_statement(str(row.get("left_ref") or ""))
            right = self._behavior_statement(str(row.get("right_ref") or ""))
            if left is None or right is None:
                row["status"] = "resolved"
                row["verdict"] = "compatible"
                row["conclusion"] = "引用的假设或决定已失效/被替代，不再处于当前生效上下文"
                row["conclusion_evidence"] = row.get("evidence", "")
                continue
            unchanged = (left.get("hash") == row.get("left_hash")
                         and right.get("hash") == row.get("right_hash"))
            if unchanged:
                row["status"] = "resolved"
                row["verdict"] = "compatible"
                row["conclusion"] = "当前结构化内容重新核对后不再命中冲突候选"
                row["conclusion_evidence"] = row.get("evidence", "")
            else:
                row["status"] = "open"
                row["reviews"] = []
                row["verdict"] = ""
                row["conclusion"] = ""
                row["issue_id"] = None
                row["review_attempts"] = 0

    def pending_behavior_candidates(self) -> list[dict[str, Any]]:
        return [row for row in self.constraint_review_candidates
                if row.get("kind") == "behavior"
                and row.get("status") in {"open", "uncertain"}
                and int(row.get("review_attempts") or 0) < 2
                and self._behavior_candidate_current(row)]

    def _behavior_candidate_current(self, row: dict[str, Any]) -> bool:
        left = self._behavior_statement(str(row.get("left_ref") or ""))
        right = self._behavior_statement(str(row.get("right_ref") or ""))
        if left is None or right is None:
            return False
        current = content_hash({
            left["ref"]: left["hash"], right["ref"]: right["hash"],
            "left_text": left["text"], "right_text": right["text"],
        })
        return current == row.get("target_hash")

    def register_constraint_candidate(self, *, constraint: str, target_ref: str,
                                      candidate_text: str, evidence: str,
                                      assessment: str, suggested_target: str,
                                      subject: str = "") -> dict[str, Any]:
        target_hash = self._candidate_target_hash(target_ref)
        existing = next((row for row in self.constraint_review_candidates
                         if row.get("kind", "constraint") == "constraint"
                         and row.get("constraint") == constraint
                         and row.get("target_ref") == target_ref), None)
        if existing is not None:
            if existing.get("target_hash") != target_hash:
                existing.setdefault("history", []).append({
                    "target_hash": existing.get("target_hash"),
                    "status": existing.get("status"),
                    "verdict": existing.get("verdict"),
                    "reviews": deepcopy(existing.get("reviews") or []),
                    "invalidated_at": now_iso(),
                    "reason": "目标条目内容已修改",
                })
                existing.update({
                    "target_hash": target_hash, "candidate_text": candidate_text,
                    "evidence": evidence, "assessment": assessment,
                    "subject": subject, "suggested_target": suggested_target,
                    "status": "open", "verdict": "", "conclusion": "",
                    "conclusion_evidence": "", "reviews": [], "issue_id": None,
                    "review_attempts": 0, "source_version": self.version,
                    "source_hash": self.hash,
                })
            else:
                existing["candidate_text"] = candidate_text
                existing["evidence"] = evidence or existing.get("evidence", "")
                existing["suggested_target"] = suggested_target
                existing["assessment"] = assessment
                existing["subject"] = subject or existing.get("subject", "")
            return existing
        row = {
            "id": self._next_id("CAND", self.constraint_review_candidates, width=3),
            "kind": "constraint",
            "constraint": constraint, "target_ref": target_ref,
            "target_hash": target_hash, "candidate_text": candidate_text[:500],
            "evidence": evidence, "subject": subject, "assessment": assessment,
            "suggested_target": suggested_target, "status": "open",
            "verdict": "", "conclusion": "", "conclusion_evidence": "",
            "reviews": [], "history": [], "issue_id": None,
            "review_attempts": 0, "source_version": self.version,
            "source_hash": self.hash, "created_at": now_iso(),
        }
        self.constraint_review_candidates.append(row)
        return row

    def sync_constraint_candidates(self) -> None:
        active: set[tuple[str, str]] = set()
        for constraint in self.constraints:
            if not forbidden_subjects(constraint):
                continue
            targets = [(row["id"], " ".join([
                str(row.get("name") or ""), str(row.get("text") or ""),
                " ".join(row.get("rules") or []),
                " ".join(row.get("normal_flow") or []),
            ])) for row in self.requirements]
            targets += [(row["id"], str(row.get("choice") or ""))
                        for row in self.decisions
                        if row.get("satisfies") != "declined" and row.get("choice")]
            for target_ref, text in targets:
                verdict = assess_constraint(constraint, text)
                if verdict["status"] not in {"conflict", "uncertain"}:
                    continue
                active.add((constraint, target_ref))
                self.register_constraint_candidate(
                    constraint=constraint, target_ref=target_ref,
                    candidate_text=text, evidence=verdict["evidence"],
                    assessment=verdict["status"], subject=verdict.get("subject", ""),
                    suggested_target=(f"{target_ref}.text/rules"
                                      if target_ref.startswith("R-")
                                      else f"{target_ref}.choice"))
        for index, constraint in enumerate(self.constraints):
            if not forbidden_subjects(constraint):
                continue
            for other_index, other in enumerate(self.constraints):
                if other_index == index:
                    continue
                verdict = assess_constraint(constraint, other)
                if verdict["status"] not in {"conflict", "uncertain"}:
                    continue
                active.add((constraint, "constraints"))
                self.register_constraint_candidate(
                    constraint=constraint, target_ref="constraints",
                    candidate_text=other, evidence=verdict["evidence"],
                    assessment=verdict["status"], suggested_target="constraints",
                    subject=verdict.get("subject", ""))
        for row in self.constraint_review_candidates:
            if row.get("kind", "constraint") != "constraint":
                continue
            if row.get("status") in {"resolved", "obsolete"}:
                continue
            if (row.get("constraint"), row.get("target_ref")) in active:
                continue
            if self._candidate_target_hash(str(row.get("target_ref") or "")) == row.get("target_hash"):
                row["status"] = "resolved"
                row["conclusion"] = "当前目标与约束重新计算后不再命中候选"
                row["conclusion_evidence"] = row.get("evidence", "")
            else:
                row["status"] = "open"
                row["reviews"] = []
                row["verdict"] = ""
                row["issue_id"] = None
                row["target_hash"] = self._candidate_target_hash(str(row.get("target_ref") or ""))

    def pending_constraint_candidates(self) -> list[dict[str, Any]]:
        self.sync_constraint_candidates()
        return [row for row in self.constraint_review_candidates
                if row.get("kind", "constraint") == "constraint"
                and row.get("status") in {"open", "uncertain"}
                and row.get("target_hash") == self._candidate_target_hash(
                    str(row.get("target_ref") or ""))
                and int(row.get("review_attempts") or 0) < 2]

    def apply_constraint_reviews(self, role_id: str, checks: list[dict[str, Any]]) -> dict[str, int]:
        applied = {"consistent": 0, "conflict": 0, "uncertain": 0,
                   "compatible": 0, "insufficient": 0, "ignored": 0}
        for check in checks:
            candidate = next((row for row in self.constraint_review_candidates
                              if row.get("id") == check.get("candidate_id")), None)
            if candidate is None:
                applied["ignored"] += 1
                continue
            is_behavior = candidate.get("kind") == "behavior"
            current = (self._behavior_candidate_current(candidate) if is_behavior
                       else candidate.get("target_hash") == self._candidate_target_hash(
                           str(candidate.get("target_ref") or "")))
            if not current:
                applied["ignored"] += 1
                continue
            verdict = str(check.get("verdict") or "")
            if is_behavior:
                if verdict == "consistent":
                    verdict = "compatible"
                elif verdict == "uncertain":
                    verdict = "insufficient"
                if verdict not in {"compatible", "conflict", "insufficient"}:
                    applied["ignored"] += 1
                    continue
                same_condition = check.get("same_condition")
                same_action = check.get("same_action")
                if verdict == "conflict" and (same_condition is False or same_action is False):
                    verdict = "compatible"
            else:
                if verdict not in {"consistent", "conflict", "uncertain"}:
                    applied["ignored"] += 1
                    continue
                same_condition = same_action = None
            record = {
                "role": role_id, "verdict": verdict,
                "evidence": str(check.get("evidence") or ""),
                "suggestion": str(check.get("suggestion") or ""),
                "suggested_target": str(check.get("suggested_target") or
                                        candidate.get("suggested_target") or ""),
                "target_hash": candidate.get("target_hash"),
                "baseline_version": self.version, "baseline_hash": self.hash,
                "at": now_iso(),
            }
            if is_behavior:
                record["same_condition"] = same_condition
                record["same_action"] = same_action
            candidate.setdefault("reviews", []).append(record)
            candidate["review_attempts"] = int(candidate.get("review_attempts") or 0) + 1
            if verdict == "conflict":
                candidate.update({
                    "status": "conflict", "verdict": "conflict",
                    "conclusion": f"{role_id} 确认冲突",
                    "conclusion_evidence": record["evidence"],
                    "reviewed_by": role_id,
                })
                if is_behavior:
                    refs = [str(candidate.get("left_ref") or ""),
                            str(candidate.get("right_ref") or "")]
                    req_ref = next((ref for ref in refs if ref.startswith("R-")), "product")
                    issues = self._ensure_issue(
                        role_id=role_id,
                        round_no=int(self.budget.get("review_rounds") or 1) + 1,
                        requirement_id=req_ref, field_name="behavior",
                        kind="behavior_conflict",
                        text=f"行为冲突候选（{candidate['id']}）：{refs[0]} 与 {refs[1]} 结论互斥",
                        consequence=(f"{candidate.get('left_text', '')} / "
                                     f"{candidate.get('right_text', '')}；证据：{record['evidence']}"),
                        suggestion=record["suggestion"] or "修改冲突字段，消除同一条件下互斥的行为约定",
                        severity="blocking", blocking=True,
                        extra={"candidate_id": candidate["id"],
                               "target_ref": candidate.get("left_ref", ""),
                               "target_refs": [ref for ref in refs if ref],
                               "requirement_refs": [req_ref],
                               "left_ref": refs[0], "right_ref": refs[1],
                               "left_text": candidate.get("left_text", ""),
                               "right_text": candidate.get("right_text", ""),
                               "evidence": record["evidence"],
                               "suggested_target": record["suggested_target"] or
                               candidate.get("suggested_target", "")})
                    if issues:
                        candidate["issue_id"] = issues[0]["id"]
                    applied["conflict"] += 1
                    continue
                requirement_id = (candidate["target_ref"]
                                  if str(candidate.get("target_ref") or "").startswith("R-")
                                  else "product")
                issues = self._ensure_issue(
                    role_id=role_id, round_no=int(self.budget.get("review_rounds") or 1) + 1,
                    requirement_id=requirement_id, field_name="constraint",
                    kind="constraint",
                    text=("硬约束候选冲突（%s）：%s" % (candidate["id"], candidate["constraint"])),
                    consequence=("约束「%s」与 %s 不能同时成立；证据：%s" % (
                        candidate["constraint"], candidate["target_ref"],
                        record["evidence"] or candidate.get("evidence") or "")),
                    suggestion=record["suggestion"] or ("修订 %s 以满足硬约束，或由审查角色说明约束不适用"
                                                        % candidate.get("suggested_target")),
                    severity="blocking", blocking=True,
                    extra={"constraint": candidate["constraint"],
                           "forbidden_subject": candidate.get("subject") or "",
                           "candidate_id": candidate["id"],
                           "target_ref": candidate["target_ref"],
                           "candidate_text": candidate.get("candidate_text", ""),
                           "evidence": record["evidence"],
                           "suggested_target": candidate.get("suggested_target", "")})
                if issues:
                    candidate["issue_id"] = issues[0]["id"]
                applied["conflict"] += 1
            elif candidate.get("status") != "conflict":
                if is_behavior:
                    if verdict == "compatible":
                        candidate.update({
                            "status": "compatible", "verdict": "compatible",
                            "conclusion": f"{role_id} 复核为兼容补充",
                            "conclusion_evidence": record["evidence"],
                            "reviewed_by": role_id,
                        })
                        applied["compatible"] += 1
                    else:
                        candidate.update({
                            "status": "uncertain", "verdict": "insufficient",
                            "conclusion": f"{role_id} 认为信息不足，需有限补全",
                            "conclusion_evidence": record["evidence"],
                            "reviewed_by": role_id,
                        })
                        applied["insufficient"] += 1
                elif verdict == "consistent":
                    candidate.update({
                        "status": "consistent", "verdict": "consistent",
                        "conclusion": f"{role_id} 复核一致",
                        "conclusion_evidence": record["evidence"],
                        "reviewed_by": role_id,
                    })
                    applied["consistent"] += 1
                else:
                    candidate.update({
                        "status": "uncertain", "verdict": "uncertain",
                        "conclusion": f"{role_id} 无法确定",
                        "conclusion_evidence": record["evidence"],
                        "reviewed_by": role_id,
                    })
                    applied["uncertain"] += 1
                if candidate.get("issue_id"):
                    try:
                        issue = self.issue(candidate["issue_id"])
                        if issue.get("status") == "open":
                            issue["status"] = "resolved"
                            issue["resolution"] = {
                                "verified_by": role_id,
                                "note": candidate["conclusion"],
                                "evidence": record["evidence"],
                                "baseline_version": self.version,
                                "baseline_hash": self.hash,
                                "at": now_iso(),
                            }
                    except ContractError:
                        pass
        return applied

    def _add_condition(self, condition: dict[str, Any], *, requirement_id: str,
                       issue_id: str) -> None:
        text = str(condition.get("text") or "").strip()
        for existing in self.conditions:
            same_text = re.sub(r"\s+", "", str(existing.get("text") or "")) == re.sub(r"\s+", "", text)
            same_internal = False
            if not same_text and "delivery_contract" in text:
                left = evaluate_internal_condition(text, self.product)
                right = evaluate_internal_condition(str(existing.get("text") or ""), self.product)
                if left.get("internal") and right.get("internal"):
                    same_internal = ([row.get("check") for row in left.get("checks") or []]
                                     == [row.get("check") for row in right.get("checks") or []])
            if same_text or same_internal:
                # 重复条件合并并保留来源，不再制造新的阻断问题。
                sources = list(existing.get("sources") or [])
                source_ref = {"issue_id": issue_id, "requirement_id": requirement_id}
                if source_ref not in sources:
                    sources.append(source_ref)
                existing["sources"] = sources
                return
        row = {
            "id": self._next_id("COND", self.conditions),
            "requirement_id": requirement_id,
            "issue_id": issue_id,
            "sources": [{"issue_id": issue_id, "requirement_id": requirement_id}],
            "text": text,
            "required": bool(condition.get("required", True)),
            "status": condition.get("status") if condition.get("status") in {"open", "satisfied", "dropped"} else "open",
        }
        self.conditions.append(row)
        if row["required"] and row["status"] != "satisfied":
            internal = evaluate_internal_condition(row["text"], self.product)
            if internal.get("internal") and internal.get("satisfied"):
                row["status"] = "satisfied"
                row["satisfied_by"] = "internal_consistency"
                row["satisfied_at"] = now_iso()
                row["evidence"] = internal["checks"]
                return
            self._ensure_issue(
                role_id="system", round_no=0, requirement_id=requirement_id or "product",
                field_name="condition", kind="condition",
                text=f"必需条件尚未落实：{row['text']}",
                consequence="条件未落实前无法进入下一阶段",
                suggestion="落实该条件，或在审查中将其明确移出本版",
                severity="blocking")

    def refresh_internal_conditions(self) -> None:
        """按实际字段复核内部一致性条件；满足即关闭并合并重复阻断，外部依赖保持原状。"""
        for condition in self.conditions:
            if not isinstance(condition, dict):
                continue
            if condition.get("status") == "dropped":
                continue
            result = evaluate_internal_condition(str(condition.get("text") or ""), self.product)
            if not result.get("internal"):
                continue
            condition["internal_check"] = result
            if condition.get("status") == "open" and result.get("satisfied"):
                condition["status"] = "satisfied"
                condition["satisfied_by"] = "internal_consistency"
                condition["satisfied_at"] = now_iso()
                condition["evidence"] = result.get("checks") or []
        # 合并等价内部条件（保留最早一条作为主条件与来源列表）。
        seen: dict[tuple, dict[str, Any]] = {}
        for condition in self.conditions:
            if not isinstance(condition, dict) or condition.get("status") == "dropped":
                continue
            result = condition.get("internal_check") or evaluate_internal_condition(
                str(condition.get("text") or ""), self.product)
            if not result.get("internal"):
                continue
            key = re.sub(r"\s+", "", str(condition.get("text") or ""))
            check_key = tuple(row.get("check") for row in result.get("checks") or [])
            identity = key if key else check_key
            existing = seen.get(identity)
            if existing is None:
                seen[identity] = condition
                continue
            sources = list(existing.get("sources") or [])
            for source in condition.get("sources") or []:
                if source not in sources:
                    sources.append(source)
            existing["sources"] = sources
            condition["status"] = "dropped"
            condition["merged_into"] = existing.get("id")
            condition["reason"] = "重复内部一致性条件已合并"
        # 关闭对应已满足条件的问题记录（只关闭由条件生成的 condition/precondition 问题）。
        satisfied = [row for row in self.conditions
                     if isinstance(row, dict) and row.get("status") == "satisfied"]
        for issue in self.issues:
            if issue.get("status") not in {"open", "pending_verification"}:
                continue
            if issue.get("field") not in {"condition", "precondition"}:
                continue
            text = str(issue.get("text") or "")
            matched = [row for row in satisfied
                       if str(row.get("text") or "") in text
                       or str(row.get("id") or "") in text]
            if not matched:
                continue
            unresolved = [row for row in self.conditions
                          if isinstance(row, dict)
                          and row.get("status") not in {"satisfied", "dropped"}
                          and (str(row.get("text") or "") in text
                               or str(row.get("id") or "") in text)]
            if unresolved:
                continue
            issue["status"] = "resolved"
            issue["closed_version"] = self.version
            issue["closed_hash"] = self.hash
            issue["resolution"] = {
                "verified_by": "system:internal_consistency",
                "note": "内部交付一致性条件已按实际字段满足并关闭（条件重复项已合并）",
                "evidence": matched[0].get("evidence") or [],
                "baseline_version": self.version,
                "baseline_hash": self.hash,
                "at": now_iso(),
            }
            issue["last_rejection"] = None
            issue["last_rejection_detail"] = None

    def _new_revision(self, issue: dict[str, Any], *, action: str, requirement_id: str,
                      reason: str, policy: str, changed_fields: list[str],
                      before: Any = None, after: Any = None,
                      version_before: int | None = None,
                      hash_before: str | None = None,
                      extra: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {
            "id": self._next_id("REV", self.revisions),
            "issue_id": issue["id"],
            "action": action,
            "requirement_id": requirement_id,
            "round": issue.get("round"),
            "reason": reason,
            "policy": policy,
            "changed_fields": list(changed_fields),
            "before": deepcopy(before),
            "after": deepcopy(after),
            "version_before": version_before if version_before is not None else self.version,
            "hash_before": hash_before or "",
            "baseline_version": self.version,
            "baseline_hash": self.hash,
            "verified": None,
            "created_at": now_iso(),
        }
        if extra:
            record.update(deepcopy(extra))
        self.revisions.append(record)
        return record

    def _detect_oscillation(self, issue: dict[str, Any],
                            revision: dict[str, Any] | None) -> bool:
        if revision is None:
            return False
        before = revision.get("before")
        after = revision.get("after")
        req_id = str(revision.get("requirement_id") or issue.get("requirement_id") or "")
        fields = set(revision.get("changed_fields") or [])
        if before is None and after is None:
            product_before = revision.get("product_before")
            product_after = revision.get("product_after")
            if product_before is None or product_after is None:
                return False
            for old in self.revisions:
                if old.get("id") == revision.get("id"):
                    continue
                if str(old.get("requirement_id") or issue.get("requirement_id") or "") != req_id:
                    continue
                if old.get("product_before") == product_after and old.get("product_after") == product_before:
                    return True
            return False
        for old in self.revisions:
            if old.get("id") == revision.get("id"):
                continue
            if str(old.get("requirement_id") or "") != req_id:
                continue
            if fields and not (set(old.get("changed_fields") or []) & fields):
                continue
            if old.get("after") == before and old.get("before") == after:
                return True
        return False

    def issue_group_revisions(self, issue: dict[str, Any]) -> list[dict[str, Any]]:
        """收集当前问题组全部有效修订，不再只取 issue.revision_id 的最后一条。"""
        group = self.group_for_issue(str(issue.get("id") or "")) or {}
        group_ids = {str(issue.get("id") or "")}
        group_ids.update(str(item) for item in (group.get("issue_ids") or []))
        group_ids.update(str(item) for item in (issue.get("group_issue_ids") or []))
        revisions: list[dict[str, Any]] = []
        for candidate in self.revisions:
            if not isinstance(candidate, dict):
                continue
            covered = {str(item) for item in (candidate.get("covered_issue_ids") or [])}
            if str(candidate.get("issue_id") or "") in group_ids or covered & group_ids:
                revisions.append(candidate)
        revision = next((row for row in self.revisions
                         if str(row.get("id") or "") == str(issue.get("revision_id") or "")), None)
        if revision is not None and revision not in revisions:
            revisions.append(revision)
        return revisions

    def apply_verifications(self, checks: list[dict[str, Any]], *, role_id: str) -> dict[str, Any]:
        resolved = 0
        failed = 0
        failed_ids: list[str] = []
        for check in checks:
            try:
                issue = self.issue(check["issue_id"])
            except ContractError:
                continue
            if issue.get("status") != "pending_verification":
                continue
            revisions = self.issue_group_revisions(issue)
            revision = revisions[-1] if revisions else None
            if check.get("verified"):
                issue["status"] = "resolved"
                issue["closed_version"] = self.version
                issue["closed_hash"] = self.hash
                issue["resolution"] = {
                    "verified_by": role_id,
                    "note": check.get("note", ""),
                    "baseline_version": self.version,
                    "baseline_hash": self.hash,
                    "revision_id": issue.get("revision_id"),
                    "at": now_iso(),
                }
                for verified_revision in revisions:
                    control = verified_revision.get("acceptance_control")
                    if isinstance(control, dict):
                        control["pending_independent_review"] = False
                        control["verified_by"] = role_id
                        control["verified_at"] = now_iso()
                        control["note"] = check.get("note", "")
                group = self.group_for_issue(issue["id"])
                if group:
                    group["status"] = "resolved"
                    group["resolved_version"] = self.version
                    group["resolved_hash"] = self.hash
                    for member_id in group.get("issue_ids") or []:
                        if str(member_id) == str(issue["id"]):
                            continue
                        try:
                            member = self.issue(str(member_id))
                        except ContractError:
                            continue
                        if member.get("status") in {"grouped", "pending_verification", "open"}:
                            member["status"] = "resolved"
                            member["closed_version"] = self.version
                            member["closed_hash"] = self.hash
                            member["resolution"] = {
                                **deepcopy(issue["resolution"]),
                                "group_id": group["id"],
                                "resolved_through_issue_id": issue["id"],
                                "note": check.get("note", ""),
                            }
                for item in revisions:
                    item["verified"] = {
                        "role": role_id, "note": check.get("note", ""),
                        "baseline_version": self.version, "baseline_hash": self.hash,
                        "at": now_iso(),
                    }
                controlled = issue.get("controlled_review_task")
                if isinstance(controlled, dict):
                    controlled.update({
                        "status": "verified", "verified_by": role_id,
                        "verified_at": now_iso(), "note": check.get("note", ""),
                        "baseline_version": self.version, "baseline_hash": self.hash,
                    })
                resolved += 1
            else:
                issue["status"] = "open"
                group = self.group_for_issue(issue["id"])
                if group:
                    group["status"] = "open"
                    for member_id in group.get("issue_ids") or []:
                        if str(member_id) == str(issue["id"]):
                            continue
                        try:
                            member = self.issue(str(member_id))
                        except ContractError:
                            continue
                        if member.get("status") == "grouped":
                            member["status"] = "open"
                            member["revision_id"] = None
                attempt = int(issue.get("fix_attempts") or 0) + 1
                issue["fix_attempts"] = attempt
                oscillation = self._detect_oscillation(issue, revision)
                if oscillation:
                    issue["oscillation_detected"] = True
                    self.budget["oscillation_detected"] = True
                record = {
                    "role": role_id, "note": check.get("note", ""),
                    "attempt": attempt,
                    "revision_id": issue.get("revision_id"),
                    "oscillation": oscillation,
                    "baseline_version": self.version, "baseline_hash": self.hash,
                    "at": now_iso(),
                }
                issue["last_verification"] = record
                controlled = issue.get("controlled_review_task")
                if isinstance(controlled, dict):
                    controlled.update({
                        "status": "requires_repair", "checked_by": role_id,
                        "checked_at": now_iso(), "note": check.get("note", ""),
                        "baseline_version": self.version, "baseline_hash": self.hash,
                    })
                issue.setdefault("failed_fixes", []).append({
                    **record,
                    "revision_ids": [str(item.get("id")) for item in revisions if item.get("id")],
                    "revisions": [{
                        "id": item.get("id"), "issue_id": item.get("issue_id"),
                        "requirement_id": item.get("requirement_id"),
                        "changed_fields": list(item.get("changed_fields") or []),
                        "before": deepcopy(item.get("before")),
                        "after": deepcopy(item.get("after")),
                        "product_before": deepcopy(item.get("product_before")),
                        "product_after": deepcopy(item.get("product_after")),
                    } for item in revisions],
                    "before": deepcopy((revision or {}).get("before")),
                    "after": deepcopy((revision or {}).get("after")),
                    "changed_fields": list((revision or {}).get("changed_fields") or []),
                })
                if not issue.get("counterexample"):
                    issue["counterexample"] = str(
                        issue.get("text") or issue.get("consequence") or "")
                failed += 1
                failed_ids.append(issue["id"])
        return {"resolved": resolved, "failed": failed, "failed_ids": failed_ids}

    def review_task_key(self, role_id: str) -> str:
        return (f"review:v{self.version}:{self.hash}:{role_id}:"
                f"{REVIEW_PROTOCOL_VERSION}")

    def review_row_valid(self, row: dict[str, Any]) -> bool:
        return (row.get("baseline_version") == self.version
                and row.get("baseline_hash") == self.hash
                and str(row.get("review_protocol_version") or "")
                == REVIEW_PROTOCOL_VERSION)

    def current_review_roles(
            self, roles: tuple[str, ...] = REQUIRED_REVIEW_ROLES) -> set[str]:
        return {
            str(row.get("role")) for row in self.reviews
            if self.review_row_valid(row) and str(row.get("role")) in roles}

    def missing_review_roles(self, roles: tuple[str, ...] = REQUIRED_REVIEW_ROLES) -> list[str]:
        current = self.current_review_roles(roles)
        return [role for role in roles if role not in current]

    def _compute_review_scope(self, batch_records: list[dict[str, Any]]) -> dict[str, Any]:
        changed_paths: list[str] = []
        fields_by_req: dict[str, set[str]] = {}
        basis: list[str] = []
        global_reason = ""
        by_id = {str(row.get("id")): row for row in self.requirements if row.get("id")}
        decisions_by_id = {str(row.get("id")): row for row in self.decisions if row.get("id")}
        for record in batch_records:
            rid = str(record.get("requirement_id") or "")
            changed = [str(item) for item in (record.get("changed_fields") or [])]
            changed_paths.extend(item for item in changed if item not in changed_paths)
            if "new_requirement" in changed:
                global_reason = global_reason or "新增需求扩大了交付范围"
            if (record.get("product_before") is not None
                    or any(item.startswith("product:") or item.startswith("product.")
                           for item in changed)):
                global_reason = global_reason or "涉及产品级或交付契约变更"
            if record.get("decision_table"):
                global_reason = global_reason or "决策表属于全局规则"
            for field_name in changed:
                if field_name in {"covered_by_batch", "new_requirement", "condition"}:
                    continue
                if field_name.startswith(("product:", "product.", "decision_table:",
                                          "assumption:", "decision:")):
                    continue
                if rid and rid != "product":
                    fields_by_req.setdefault(rid, set()).add(field_name)
            if record.get("acceptance_control") and rid and rid != "product":
                fields_by_req.setdefault(rid, set()).add("acceptance")
            for update in record.get("decision_updates") or []:
                did = str(update.get("id") or "")
                affected: set[str] = set()
                ref_req = str(update.get("requirement_id") or "").strip()
                if ref_req in by_id:
                    affected.add(ref_req)
                if did and did in decisions_by_id:
                    owner = str((decisions_by_id[did] or {}).get("requirement_id") or "").strip()
                    if owner in by_id:
                        affected.add(owner)
                for req in self.requirements:
                    if did and any(did in str(ref) for ref in (req.get("decisions") or [])):
                        affected.add(str(req.get("id")))
                if not affected:
                    global_reason = global_reason or "决定变更缺少可定位的需求引用"
                for target_rid in affected:
                    fields_by_req.setdefault(target_rid, set()).add("rules")
            for update in record.get("assumption_updates") or []:
                aid = str(update.get("id") or "")
                affected = set()
                for req in self.requirements:
                    refs = [*(req.get("assumptions") or []), *(req.get("rules") or []),
                            str(req.get("text") or "")]
                    if aid and any(aid in str(ref) for ref in refs):
                        affected.add(str(req.get("id")))
                if not affected:
                    global_reason = global_reason or "假设变更缺少可定位的需求引用"
                for target_rid in affected:
                    fields_by_req.setdefault(target_rid, set()).add("rules")
        if not global_reason:
            # 需求引用属于结构依赖：被修改需求引用到的其他需求一并纳入影响范围。
            expanded = set(fields_by_req)
            for rid in list(fields_by_req):
                row = by_id.get(rid) or {}
                blob = " ".join(str(value) for key in REQUIREMENT_FIELDS
                                for value in (row.get(key) if isinstance(row.get(key), list)
                                              else [row.get(key)])
                                if value)
                for ref in re.findall(r"\bR-\d+\b", blob):
                    if ref in by_id and ref != rid:
                        expanded.add(ref)
            for ref in expanded - set(fields_by_req):
                fields_by_req[ref] = {"text"}
            if len(fields_by_req) > 1:
                global_reason = global_reason or "跨需求影响无法限定到单一需求"
        role_set: set[str] = set()
        if not global_reason:
            for rid, fields in fields_by_req.items():
                for field_name in fields:
                    mapped = REVIEW_SCOPE_FIELD_ROLES.get(field_name)
                    if not mapped:
                        global_reason = global_reason or f"字段 {field_name} 的审查范围无法确定"
                        break
                    role_set.update(mapped)
                    basis.append(f"{rid}.{field_name} => {'/'.join(mapped)}")
                if global_reason:
                    break
        if not global_reason and not role_set:
            global_reason = "无法从变更内容确定审查范围"
        if global_reason:
            return {
                "roles": list(REQUIRED_REVIEW_ROLES), "full": True, "global": True,
                "basis": [global_reason, *basis] if global_reason else basis,
                "changed_paths": changed_paths,
                "affected_requirements": sorted(fields_by_req),
            }
        roles = [role for role in REQUIRED_REVIEW_ROLES if role in role_set]
        return {
            "roles": roles, "full": len(roles) == len(REQUIRED_REVIEW_ROLES),
            "global": len(roles) == len(REQUIRED_REVIEW_ROLES),
            "basis": basis, "changed_paths": changed_paths,
            "affected_requirements": sorted(fields_by_req),
        }

    def _record_review_scope(self, batch_records: list[dict[str, Any]]) -> dict[str, Any]:
        scope = self._compute_review_scope(batch_records)
        digest = self.hash
        key = f"{self.version}:{digest}"
        record = {
            **scope, "version": self.version, "hash": digest, "at": now_iso(),
        }
        scopes = self.budget.setdefault("review_scope_by_version", {})
        scopes[key] = record
        if len(scopes) > 50:
            for stale_key in list(scopes)[:-50]:
                if stale_key != key:
                    scopes.pop(stale_key, None)
        pending_roles = [role for role in REQUIRED_REVIEW_ROLES
                         if role not in record["roles"]]
        self.budget["pending_review"] = {
            "version": self.version, "hash": digest,
            "scope_roles": list(record["roles"]),
            "pending_roles": pending_roles, "full_required": True,
            "updated_at": now_iso(),
        }
        log = self.budget.setdefault("review_scope_log", [])
        log.append({
            "version": self.version, "hash": digest, "roles": list(record["roles"]),
            "global": bool(record.get("global")), "full": bool(record.get("full")),
            "basis": list(record.get("basis") or []),
            "affected_requirements": list(record.get("affected_requirements") or []),
            "pending_roles": pending_roles, "at": now_iso(),
        })
        if len(log) > 100:
            del log[:-100]
        return record

    def review_scope_for_current_version(self) -> dict[str, Any] | None:
        scopes = self.budget.get("review_scope_by_version")
        if not isinstance(scopes, dict):
            return None
        record = scopes.get(f"{self.version}:{self.hash}")
        return record if isinstance(record, dict) else None

    def scheduled_review_roles(self, *, full: bool = False) -> list[str]:
        if full:
            return list(REQUIRED_REVIEW_ROLES)
        scope = self.review_scope_for_current_version()
        if not scope or scope.get("global") or scope.get("full"):
            return list(REQUIRED_REVIEW_ROLES)
        roles = {str(item) for item in (scope.get("roles") or [])}
        ordered = [role for role in REQUIRED_REVIEW_ROLES if role in roles]
        return ordered or list(REQUIRED_REVIEW_ROLES)

    def missing_scheduled_review_roles(self, *, full: bool = False) -> list[str]:
        current = self.current_review_roles()
        return [role for role in self.scheduled_review_roles(full=full)
                if role not in current]

    def pending_review_roles(self) -> list[str]:
        current = self.current_review_roles()
        scheduled = set(self.scheduled_review_roles())
        return [role for role in REQUIRED_REVIEW_ROLES
                if role not in current and role not in scheduled]

    def record_call_metric(self, operation: str, *, planned: int = 0,
                           actual: int = 0, **detail: Any) -> dict[str, Any]:
        metrics = self.budget.setdefault("call_metrics", {})
        entry = metrics.setdefault(operation, {
            "planned_calls": 0, "actual_calls": 0, "events": [],
        })
        entry["planned_calls"] = int(entry.get("planned_calls") or 0) + int(planned)
        entry["actual_calls"] = int(entry.get("actual_calls") or 0) + int(actual)
        event = {
            "operation": operation, "planned": int(planned), "actual": int(actual),
            "at": now_iso(), **detail,
        }
        events = entry.setdefault("events", [])
        events.append(event)
        if len(events) > 200:
            del events[:-200]
        return event

    def review_task_entry(self, role_id: str) -> dict[str, Any]:
        task_id = self.review_task_key(role_id)
        return self.budget.setdefault("review_tasks", {}).setdefault(task_id, {
            "task_id": task_id, "role": role_id,
            "baseline_version": self.version, "baseline_hash": self.hash,
            "review_protocol_version": REVIEW_PROTOCOL_VERSION,
            "attempts": 0, "status": "pending",
        })

    def note_review_task_attempt(self, role_id: str) -> dict[str, Any]:
        entry = self.review_task_entry(role_id)
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry["last_attempt_at"] = now_iso()
        entry["status"] = "in_progress"
        return entry

    def review_task_exhausted(self, role_id: str) -> bool:
        entry = self.review_task_entry(role_id)
        return int(entry.get("attempts") or 0) >= MAX_REVIEW_TASK_PASSES

    def fail_review_task(self, role_id: str, *, code: str = "",
                         message: str = "") -> dict[str, Any]:
        entry = self.review_task_entry(role_id)
        entry.update({
            "status": "failed", "failed_at": now_iso(),
            "error_code": str(code or ""), "error": str(message or ""),
        })
        record = {
            "task_id": self.review_task_key(role_id), "role": role_id,
            "baseline_version": self.version, "baseline_hash": self.hash,
            "review_protocol_version": REVIEW_PROTOCOL_VERSION,
            "code": str(code or ""), "message": str(message or ""),
            "attempts": int(entry.get("attempts") or 0), "at": now_iso(),
        }
        failures = self.budget.setdefault("review_task_failures", [])
        if not any(row.get("task_id") == record["task_id"]
                   and row.get("code") == record["code"]
                   and row.get("message") == record["message"]
                   for row in failures):
            failures.append(record)
        return record

    def issues_needing_diagnosis(self) -> list[dict[str, Any]]:
        return [row for row in self.open_issues()
                if row.get("status") == "open"
                and int(row.get("fix_attempts") or 0) >= 2
                and not row.get("diagnosis")]

    def effective_progress(self, previous_signature: tuple[Any, ...]) -> bool:
        return self.progress_signature() != previous_signature

    def budget_active_seconds(self, now: float | None = None) -> float:
        accumulated = float(self.budget.get("cumulative_active_seconds") or 0.0)
        started = self.budget.get("attempt_started_at")
        if not started:
            return accumulated
        return accumulated + max(0.0, (time.time() if now is None else now) - float(started))

    def budget_exceeded(self, now: float | None = None) -> bool:
        if self.budget.get("exhausted"):
            return True
        if int(self.budget.get("total_calls") or 0) >= int(
                self.budget.get("max_total_calls") or 120):
            self.budget["exhausted"] = True
            return True
        if self.budget_active_seconds(now) >= float(
                self.budget.get("max_seconds") or 3600):
            self.budget["exhausted"] = True
            return True
        return False

    def begin_attempt(self, *, now: float | None = None, reason: str = "resume") -> dict[str, Any]:
        """记录一次新执行 attempt，但保留首次开始时间、累计耗时、调用数与失败计数。"""
        current = time.time() if now is None else float(now)
        self.budget.setdefault("first_started_at", current)
        self.budget["cumulative_active_seconds"] = float(
            self.budget.get("cumulative_active_seconds") or 0.0)
        self.budget.setdefault("max_seconds", float(
            os.getenv("IDEAFLOW_DISCUSSION_MAX_SECONDS", "3600") or 3600))
        self.budget.setdefault("max_total_calls", int(
            os.getenv("IDEAFLOW_DISCUSSION_MAX_CALLS", "120") or 120))
        self.budget.setdefault("total_calls", 0)
        previous_attempt = int(self.budget.get("attempt") or 0)
        attempt = previous_attempt + 1
        record = {
            "attempt": attempt,
            "started_at": now_iso(),
            "started_epoch": current,
            "cumulative_active_seconds": float(self.budget["cumulative_active_seconds"]),
            "total_calls": int(self.budget.get("total_calls") or 0),
            "reason": reason,
        }
        self.budget["attempt"] = attempt
        self.budget["attempt_started_at"] = current
        self.budget["started_at"] = float(self.budget["first_started_at"])
        self.budget.setdefault("attempts", []).append(record)
        return record

    def sync_active_budget(self, *, now: float | None = None) -> float:
        if self.budget.get("attempt_started_at") is not None:
            self.budget["cumulative_active_seconds"] = round(
                self.budget_active_seconds(now), 3)
            self.budget["attempt_started_at"] = time.time() if now is None else float(now)
        return float(self.budget.get("cumulative_active_seconds") or 0.0)

    def extend_budget(self, *, seconds: float = 0, calls: int = 0,
                      reason: str, actor: str = "operator") -> dict[str, Any]:
        """只有显式追加预算才增加上限，并留下审计记录；重试不会自动续期。"""
        seconds = max(0.0, float(seconds or 0))
        calls = max(0, int(calls or 0))
        if not reason.strip():
            raise ContractError("BUDGET_REASON_REQUIRED", "追加预算必须写明理由", "reason")
        self.budget["max_seconds"] = float(self.budget.get("max_seconds") or 3600) + seconds
        self.budget["max_total_calls"] = int(
            self.budget.get("max_total_calls") or 120) + calls
        if seconds or calls:
            self.budget["exhausted"] = False
        record = {"at": now_iso(), "actor": actor, "seconds": seconds,
                  "calls": calls, "reason": reason}
        self.budget.setdefault("extensions", []).append(record)
        return record

    def next_discussion_action(self, *, cycle: int, max_cycles: int,
                               repair_steps: int = 0,
                               max_repairs: int | None = None,
                               gate: dict[str, Any] | None = None) -> str:
        """正常运行与恢复共用的下一步动作判断。"""
        gate = gate or self.evaluate_gate()
        if self.budget.get("exhausted"):
            return "stop_budget"
        if gate.get("passed"):
            return "publish"
        if self.budget_exceeded():
            return "stop_budget"
        classes = set((gate.get("failure_classes") or {}).values())
        if "budget_exhausted" in classes:
            return "stop_budget"
        if self.open_issues():
            if self.issues_needing_diagnosis():
                return "diagnose"
            if any(row.get("status") == "pending_verification"
                   for row in self.open_issues()):
                if self.stop_reason == "verification_output_blocked":
                    return "stop_verification"
                return "verify"
            if cycle >= max_cycles:
                return "stop_round"
            if max_repairs is not None and repair_steps >= max_repairs:
                return "stop_round"
            return "repair"
        if "repair_required" in classes:
            return "gate_repair"
        if "candidate_pending" in classes:
            pending = [row for row in self.constraint_review_candidates
                       if row.get("status") in {"open", "uncertain"}
                       and int(row.get("review_attempts") or 0) < 2]
            return "candidate_review" if pending else "stop_candidate"
        if "review_pending" in classes:
            missing_reviews = self.missing_review_roles()
            if missing_reviews:
                if any(not self.review_task_exhausted(role) for role in missing_reviews):
                    # 业务修订轮次与当前版本审查完成度分开判断：末轮合法修订产生的新版本
                    # 仍可在硬预算内完成缺失审查；已执行过的失败任务不在此重复。
                    return "review"
                return "stop_verification"
            return "stop_round" if cycle >= max_cycles else "review"
        if "internal_error" in classes:
            return "stop_internal"
        if "external_blocked" in classes:
            return "stop_external"
        if cycle >= max_cycles:
            return "stop_round"
        return "review"

    def progress_signature(self) -> tuple[Any, ...]:
        """有效进展只看问题经独立复核关闭或候选获得有效结论；版本号不算进展。"""
        closed = tuple(sorted(
            (str(row.get("id")), str((row.get("resolution") or {}).get("verified_by") or ""),
             str(row.get("closed_version") or ""))
            for row in self.issues if row.get("status") == "resolved"))
        candidates = tuple(sorted(
            (str(row.get("id")), str(row.get("status") or ""),
             str(row.get("verdict") or ""), str(row.get("target_hash") or ""))
            for row in self.constraint_review_candidates
            if row.get("status") in {"consistent", "compatible", "conflict", "resolved"}))
        return closed, candidates

    def record_diagnosis(self, issue_id: str, diagnosis: dict[str, Any], *,
                         role_id: str) -> dict[str, Any]:
        issue = self.issue(issue_id)
        record = {
            **diagnosis,
            "role": role_id,
            "baseline_version": self.version,
            "baseline_hash": self.hash,
            "at": now_iso(),
        }
        issue["diagnosis"] = record
        self.budget.setdefault("diagnoses", []).append({
            "issue_id": issue_id, **record,
        })
        handling = str(diagnosis.get("handling") or "")
        if handling in {"internal_error", "patch_ineffective", "checker_false_positive"}:
            self.budget["internal_error"] = record
            self.stop_reason = "internal_error"
        elif handling in {"user_conflict", "external_info"}:
            issue["status"] = "blocked"
            issue["resolution"] = {
                "detail": diagnosis.get("root_cause", ""),
                "handling": handling,
                "verified_by": role_id,
                "baseline_version": self.version,
                "baseline_hash": self.hash,
                "next_action": diagnosis.get("next_action", ""),
                "at": now_iso(),
            }
            self.stop_reason = ("external_blocked" if handling == "external_info"
                                else "verification_failed")
        return issue

    # ---------- 发布门禁 ----------

    def evaluate_gate(self) -> dict[str, Any]:
        self.ensure_issue_targets()
        self.refresh_decision_issues()
        self.refresh_internal_conditions()
        checks: list[dict[str, Any]] = []

        def check(key: str, label: str, passed: bool, detail: str = "") -> None:
            checks.append({"key": key, "label": label, "passed": bool(passed), "detail": detail})

        has_requirements = bool(self.requirements)
        check("baseline_present", "存在选定的需求基线",
              has_requirements, f"{len(self.requirements)} 条需求" if has_requirements else "没有需求条目")

        # 唯一正式范围：基线只保留选定需求，不合并候选方案的历史范围。
        duplicate_texts = len({row["text"] for row in self.requirements}) != len(self.requirements)
        check("unique_scope", "已选定唯一本版产品范围",
              has_requirements and not duplicate_texts,
              "需求条目存在重复" if duplicate_texts else "基线需求即唯一正式范围")

        coverage_todos = (self.budget or {}).get("explicit_coverage_todos")
        if isinstance(coverage_todos, list) and coverage_todos:
            unresolved = [row for row in coverage_todos
                          if isinstance(row, dict) and row.get("status") != "resolved"]
            coverage_ok = not unresolved
            coverage_detail = (
                "未覆盖：" + "；".join(str(row.get("text") or row.get("id") or "")
                                     for row in unresolved[:3])
                if unresolved else "全部明确要求已按覆盖待办核对")
        else:
            missing_explicit = _explicit_missing(self.idea, self.constraints, self.requirements)
            coverage_ok = not missing_explicit
            coverage_detail = ("未覆盖：" + "；".join(missing_explicit[:3])
                               if missing_explicit else "全部明确要求已映射")
        check("explicit_coverage", "用户明确要求全部有对应落实",
              coverage_ok, coverage_detail)

        flow_problems: list[str] = []
        acceptance_problems: list[str] = []
        for row in self.requirements:
            req_id = row["id"]
            if not row.get("actors"):
                flow_problems.append(f"{req_id} 缺少参与者")
            if not row.get("trigger"):
                flow_problems.append(f"{req_id} 缺少触发方式")
            if not row.get("normal_flow"):
                flow_problems.append(f"{req_id} 缺少正常流程")
            if not row.get("exceptions"):
                flow_problems.append(f"{req_id} 缺少异常与边界规则")
            invalid_acceptance = _invalid_acceptance_items(row)
            if not row.get("acceptance") or invalid_acceptance:
                ids = "、".join(item["id"] for item in invalid_acceptance[:3])
                acceptance_problems.append(f"{req_id} 验收条件不可判定" + (f"（{ids}）" if ids else ""))
            # preconditions 是本条需求的业务前置状态，写入流程和验收即可，不作为开发阻塞。
        if not self.product.get("target_users"):
            flow_problems.append("缺少目标用户")
        if not self.product.get("scenarios"):
            flow_problems.append("缺少使用场景")
        check("flows_complete", "必要用户流程完整", not flow_problems,
              "；".join(flow_problems[:4]) if flow_problems else "参与者、触发方式、正常流程与异常规则齐全")
        check("acceptance_decidable", "各需求具备可判定的验收条件",
              bool(self.requirements) and not acceptance_problems,
              "；".join(acceptance_problems[:4]) if acceptance_problems else "验收条件均含可观察结果")

        # 门禁必须核对每条候选自身的有效复核结论，不能用“某角色审查过当前版本”代替。
        self.sync_constraint_candidates()
        self.sync_behavior_candidates()
        current_candidates = [
            row for row in self.constraint_review_candidates
            if row.get("kind", "constraint") == "constraint"
            and row.get("status") != "obsolete"
            and row.get("target_hash") == self._candidate_target_hash(
                str(row.get("target_ref") or ""))]
        unresolved_candidates = [
            row for row in current_candidates
            if row.get("status") not in {"consistent", "resolved"}]
        check("hard_constraints", "每条硬约束候选都有对应的有效复核结论",
              not unresolved_candidates,
              "；".join(
                  f"{row.get('id')} {row.get('status')} {row.get('constraint')} -> {row.get('target_ref')}"
                  for row in unresolved_candidates[:4])
              if unresolved_candidates else (
                  f"{len(current_candidates)} 条候选均有对应复核结论"
                  if current_candidates else "硬约束保持不变且无候选冲突"))

        # 同一 decision_key 只能有一个生效值；历史建议不参与门禁。
        decision_values: dict[str, set[str]] = {}
        for row in self.decisions:
            key = str(row.get("decision_key") or "").strip()
            if key:
                decision_values.setdefault(key, set()).add(str(row.get("choice") or "").strip())
        for key, value in self.decision_table.items():
            if value:
                decision_values.setdefault(key, set()).add(str(value).strip())
        conflicting_keys = [key for key, values in decision_values.items() if len(values) > 1]
        check("unique_decisions", "每项有效决定只有一个生效值",
              not conflicting_keys,
              "；".join(f"{key}: {' / '.join(sorted(values))}"
                        for key, values in decision_values.items() if key in conflicting_keys)
              if conflicting_keys else "decision_key 均只有一个生效值")

        # 自由文本的反义词/否定只提出待复核候选；程序不直接依据词语重合阻断。
        behavior_candidates = [
            row for row in self.constraint_review_candidates
            if row.get("kind") == "behavior"
            and self._behavior_candidate_current(row)
            and row.get("status") not in {"resolved", "obsolete"}]
        unresolved_behavior = [
            row for row in behavior_candidates
            if row.get("status") not in {"compatible", "consistent", "resolved"}]
        behavior_conflicts = [row for row in unresolved_behavior
                              if row.get("status") == "conflict"]
        check("contradictory_behaviors", "同一前提与动作没有互斥结论",
              not unresolved_behavior,
              "；".join(
                  f"{row.get('id')} {row.get('status')} "
                  f"{row.get('left_ref')} / {row.get('right_ref')}"
                  for row in unresolved_behavior[:3])
              if unresolved_behavior else (
                  f"{len(behavior_candidates)} 条行为候选均已复核兼容"
                  if behavior_candidates else "未发现冲突候选或互斥行为约定"))
        self._gate_behavior_state = {
            "unresolved": unresolved_behavior,
            "conflicts": behavior_conflicts,
            "unresolved_constraint": unresolved_candidates,
            "current_candidates": current_candidates,
        }

        open_issues = [row for row in self.issues
                       if row.get("status") in {"open", "pending_verification"}]
        blocked_issues = [row for row in self.issues if row.get("status") == "blocked"]
        open_blocking = [row for row in open_issues if _core_issue(row)]
        check("issues_closed", "没有未解决的核心/阻断问题",
              not open_blocking,
              "；".join(f"{row['id']} {row['text']}" for row in open_blocking[:3])
              if open_blocking else "阻断及核心行为问题均已修订并复核")
        check("no_blocked", "没有无法满足的必要条件",
              not blocked_issues,
              "；".join(f"{row['id']} {row['text']}" for row in blocked_issues[:2])
              if blocked_issues else "没有阻塞项")
        handoff_problems: list[str] = []
        tasks = self.product.get("engineering_tasks") if isinstance(self.product, dict) else []
        task_by_issue = {str(task.get("issue_id")): task for task in (tasks or [])
                         if isinstance(task, dict) and task.get("issue_id")}
        conflict_refs = set()
        for row in unresolved_behavior:
            for key in ("left_ref", "right_ref"):
                ref = str(row.get(key) or "")
                if ref.startswith(("ASM:", "ASM-", "BDEC:", "BDEC-")):
                    conflict_refs.add(ref)
                elif ref.startswith("decision_table."):
                    conflict_refs.add(ref)
        for issue in self.issues:
            if issue.get("status") != "handed_off":
                continue
            task = task_by_issue.get(str(issue.get("id")))
            if task is None:
                handoff_problems.append(f"{issue.get('id')} 转交缺少工程任务")
                continue
            if not (task.get("target_refs") and task.get("requirement_refs")
                    and task.get("closing_evidence_required")
                    and str(task.get("verification") or "").strip()):
                handoff_problems.append(f"{issue.get('id')} 转交任务缺少来源或关闭要求")
            if (str(issue.get("rule_status") or "") in {"determined", "implementation"}
                    or task.get("task_type") == "test"):
                if not (task.get("rule_refs") and str(task.get("unique_expectation") or "").strip()
                        and task.get("preconditions")):
                    handoff_problems.append(
                        f"{issue.get('id')} 转交缺少规则引用、唯一预期或适用前提依据")
            refs = {str(x) for x in (issue.get("target_refs") or [])}\
                | {str(x) for x in (issue.get("requirement_refs") or [])}
            if refs & conflict_refs or any(ref in str(issue.get("text") or "") or
                                           ref in str(issue.get("counterexample") or "")
                                           for ref in conflict_refs):
                handoff_problems.append(
                    f"{issue.get('id')} 涉及当前生效口径冲突，必须在需求阶段解决")
        check("handoff_ready", "转交工程任务的产品行为已唯一且可追溯",
              not handoff_problems,
              "；".join(handoff_problems[:3]) if handoff_problems
              else "转交项均有来源、关闭要求且不涉及未解决产品口径冲突")
        pending_facts = [row for row in self.fact_checks
                         if not row.get("verified")]
        check("facts_verified", "技术事实争议已有可核对证据",
              not pending_facts,
              "；".join(
                  f"{row.get('id')} {row.get('issue_id')} "
                  f"{str(row.get('proposition') or '')[:60]}"
                  for row in pending_facts[:3])
              if pending_facts else "事实争议均已核验或无事实待验证项")
        human_hits = self.human_pending_decisions()
        check("no_human_pending_decisions", "没有留给人工裁决的待办取舍",
              not human_hits,
              "；".join(f"{row['label']}：{row['snippet']}" for row in human_hits[:3])
              if human_hits else "全部普通取舍已由协调者自动裁决")
        stale_refs = self.stale_references()
        check("references_valid", "需求引用编号均存在",
              not stale_refs,
              "；".join(f"{label}: {token}" for label, token in stale_refs[:3])
              if stale_refs else "未发现悬空需求引用")

        raw_delivery = self.product.get("delivery_contract") \
            if isinstance(self.product, dict) else None
        delivery_problems: list[str] = []
        reviewed_delivery_problems: list[str] = []
        if raw_delivery is not None:
            if not isinstance(raw_delivery, dict):
                delivery_problems.append("delivery_contract 必须是对象")
            else:
                try:
                    delivery = normalize_delivery_contract(
                        raw_delivery, idea=self.idea,
                        platform=list(self.product.get("platform") or []),
                        user_text=" ".join([self.idea, *self.constraints]))
                    if delivery.get("supported") is False:
                        delivery_problems.append(
                            f"不支持的项目类型 {delivery.get('app_type')}："
                            f"{delivery.get('unsupported_reason', '')}")
                    if delivery.get("source") == "reviewed_default":
                        from_decisions = delivery.get("decisions") or []
                        missing_reason = [
                            str(row.get("field")) for row in from_decisions
                            if row.get("source") == "reviewed_default"
                            and not str(row.get("reason") or "").strip()]
                        if not from_decisions:
                            reviewed_delivery_problems.append("默认交付契约缺少逐项默认决定")
                        if missing_reason:
                            reviewed_delivery_problems.append(
                                "默认决定缺少依据：" + "、".join(missing_reason))
                        current_hash = self.hash
                        current_roles = sorted(self.current_review_roles())
                        missing_roles = [role for role in REQUIRED_REVIEW_ROLES
                                         if role not in current_roles]
                        if missing_roles:
                            reviewed_delivery_problems.append(
                                "默认交付契约缺少当前版本审查：" + "、".join(missing_roles))
                except ContractError as error:
                    delivery_problems.append(str(error))
        check("delivery_contract_valid", "交付契约类型与约束合法",
              not delivery_problems,
              "；".join(delivery_problems[:3]) if delivery_problems
              else ("未声明交付契约（旧基线兼容）" if raw_delivery is None
                    else "交付契约字段与类型合法"))
        check("delivery_contract_reviewed", "默认交付决定有当前版本审查依据",
              not reviewed_delivery_problems,
              "；".join(reviewed_delivery_problems[:3]) if reviewed_delivery_problems
              else "交付契约来源清晰且有当前版本审查依据")

        open_conditions = [row.get("text", "") for row in self.conditions
                           if row.get("required", True)
                           and row.get("status") not in {"satisfied", "dropped"}]
        for row in self.requirements:
            for dependency in row.get("external_dependencies") or []:
                matched = [c for c in self.conditions
                           if c.get("requirement_id") == row["id"]
                           and c.get("text") == dependency]
                if not matched or not all(c.get("status") == "satisfied" for c in matched):
                    open_conditions.append(f"外部依赖未落实：{dependency}")
        check("conditions_resolved", "开发所需外部依赖均已落实",
              not open_conditions,
              "；".join(open_conditions[:3])
              if open_conditions else "外部依赖均已落实或无需额外依赖")

        human_state = (self.budget or {}).get("human_inputs") or {}
        human_inputs = list(human_state.get("inputs") or [])
        human_problems: list[str] = []
        latest_required: dict[str, Any] | None = None
        status_labels = {
            "received": "已收到", "generating_preview": "生成预览中",
            "pending_confirmation": "待确认", "candidate_pending_review": "候选待复核",
            "applied": "已落实", "needs_supplement": "需补充",
            "blocked": "处理受阻", "withdrawn": "已撤回",
            "not_adopted": "不采纳", "superseded": "已替代",
            "pending": "待处理", "processing": "生成预览中",
            "needs_clarification": "需补充", "rejected": "处理受阻", "failed": "处理受阻",
        }
        for row in sorted(human_inputs, key=lambda item: int(item.get("sequence") or 0)):
            status = str(row.get("status") or "received")
            if status in {"superseded", "withdrawn"}:
                continue
            category = str(row.get("category") or "change")
            rid = str(row.get("id") or "?")
            seq = int(row.get("sequence") or 0)
            if category == "suggestion" and status == "not_adopted":
                if not str(row.get("resolution_reason") or "").strip():
                    human_problems.append(f"{rid}（#{seq} 普通建议）未采纳但缺少理由")
                continue
            if status != "applied":
                label = status_labels.get(status, status)
                failure = str(row.get("failure_stage") or "")
                human_problems.append(
                    f"{rid}（#{seq} {category}）{label}" + (f"（{failure}）" if failure else ""))
                continue
            if category not in {"change", "issue"}:
                continue
            resolution = row.get("resolution") or {}
            via = str(row.get("resolution_via") or resolution.get("via") or "")
            if row.get("applied_version") is None and not via == "initial_draft":
                human_problems.append(f"{rid}（#{seq}）已标记落实但缺少落实版本引用")
            if via != "initial_draft":
                if not str(row.get("resolution_issue_id") or resolution.get("issue_id") or "").strip():
                    human_problems.append(f"{rid}（#{seq}）缺少落实问题/修订引用")
                if not str(row.get("resolution_verified_by")
                           or resolution.get("verified_by") or "").strip():
                    human_problems.append(f"{rid}（#{seq}）缺少独立复核结果")
            if category == "change":
                latest_required = row
        if latest_required is not None:
            reviewed_roles = self.current_review_roles()
            missing_for_human = [role for role in REQUIRED_REVIEW_ROLES
                                 if role not in reviewed_roles]
            current_review_ok = bool(self.reviews) and not missing_for_human and all(
                row.get("baseline_hash") == self.hash
                for row in self.reviews if row.get("baseline_version") == self.version)
            if not current_review_ok:
                human_problems.append(
                    "人工变更落实后缺少绑定当前版本的角色审查"
                    + ("：" + "、".join(missing_for_human) if missing_for_human else ""))
        blocked_inputs = [row for row in human_inputs if str(row.get("status") or "") == "blocked"]
        if blocked_inputs and not human_problems:
            human_problems.append(
                "存在处理受阻的人工输入："
                + "、".join(str(item.get("id") or "?") for item in blocked_inputs[:3]))
        if human_state:
            aligned_seq = int(human_state.get("aligned_sequence") or 0)
            max_seq = int(human_state.get("max_sequence") or 0)
            human_detail = (f"已对齐至输入 #{aligned_seq}/{max_seq}"
                            if not human_problems else "；".join(human_problems[:4]))
        else:
            human_detail = "未收到人工输入"
        check("human_inputs_aligned", "人工输入已对齐", not human_problems, human_detail)

        current_hash = self.hash
        reviewed_roles = self.current_review_roles()
        missing_roles = [role for role in REQUIRED_REVIEW_ROLES if role not in reviewed_roles]
        check("role_reviews", "必需角色完成当前版本审查",
              not missing_roles,
              "未审查当前版本：" + "、".join(missing_roles) if missing_roles else "全部必需角色已审查")
        missing_outputs = list((self.budget or {}).get("missing_required_roles") or [])
        check("required_role_outputs", "必需角色输出完整且已恢复",
              not missing_outputs,
              "恢复耗尽仍缺失：" + "、".join(
                  f"{row.get('stage')}/{row.get('role')}({row.get('code')})"
                  for row in missing_outputs[:4]) if missing_outputs else "必需角色输出完整")
        check("review_version_bound", "审查绑定的内容哈希匹配",
              all(row.get("baseline_hash") == current_hash
                  for row in self.reviews if row.get("baseline_version") == self.version)
              if self.reviews else False,
              f"基线 v{self.version} · {current_hash[:12]}")

        # 旧版本评审不计入当前版本；这里显式记录失效检查结果。
        stale_reviews = [row for row in self.reviews
                         if row.get("baseline_version") != self.version
                         or row.get("baseline_hash") != current_hash]
        check("stale_reviews_ignored", "旧版本评审不计入当前版本",
              not any(row.get("baseline_version") == self.version
                      and row.get("baseline_hash") != current_hash
                      for row in self.reviews),
              f"已忽略 {len(stale_reviews)} 条旧版本记录" if stale_reviews else "无旧版本记录")

        budget_exhausted = bool((self.budget or {}).get("exhausted"))
        check("budget", "预算未耗尽或无需继续修订",
              not budget_exhausted or not open_issues,
              "预算已耗尽" if budget_exhausted and open_issues else "预算充足")

        reasons = [row["detail"] for row in checks if not row["passed"] and row["detail"]]
        behavior_state = getattr(self, "_gate_behavior_state", {})
        unresolved_constraint = behavior_state.get("unresolved_constraint") or []
        unresolved_behavior = behavior_state.get("unresolved") or []

        def classify(row: dict[str, Any]) -> str:
            key = row["key"]
            detail = row.get("detail", "")
            if key == "human_inputs_aligned":
                return "human_input_blocked"
            if key == "role_reviews":
                return "review_pending"
            if key == "required_role_outputs":
                return "external_blocked"
            if key == "delivery_contract_reviewed":
                if "缺少当前版本审查" in detail or "缺少逐项默认决定" in detail:
                    return "review_pending"
                return "repair_required"
            if key == "hard_constraints":
                if any(str(item.get("status")) in {"open", "uncertain"}
                       for item in unresolved_constraint):
                    return "candidate_pending"
                return "repair_required"
            if key == "contradictory_behaviors":
                if any(str(item.get("status")) in {"open", "uncertain"}
                       for item in unresolved_behavior):
                    return "candidate_pending"
                return "repair_required"
            if key in {"no_blocked", "conditions_resolved", "facts_verified"}:
                return "external_blocked"
            if key == "budget":
                return "budget_exhausted"
            if key == "review_version_bound":
                if not self.reviews or missing_roles:
                    return "review_pending"
                return "internal_error"
            if key == "stale_reviews_ignored":
                return "internal_error"
            if key == "handoff_ready":
                return "repair_required"
            if key in {"issues_closed", "baseline_present", "unique_scope",
                       "explicit_coverage", "flows_complete", "acceptance_decidable",
                       "unique_decisions", "no_human_pending_decisions",
                       "references_valid", "delivery_contract_valid"}:
                return "repair_required"
            return "internal_error"

        failures = []
        for row in checks:
            if row["passed"]:
                continue
            failure = {"check": row["key"], "class": classify(row),
                       "detail": row.get("detail", "")}
            failures.append(failure)
        failure_classes = {row["check"]: row["class"] for row in failures}
        stop_classes = {"external_blocked", "budget_exhausted", "internal_error",
                        "human_input_blocked"}
        stop = any(row["class"] in stop_classes for row in failures)
        passed = all(row["passed"] for row in checks)
        return {
            "passed": passed,
            "stop": stop and not passed,
            "baseline_id": self.baseline_id,
            "baseline_version": self.version,
            "baseline_hash": current_hash,
            "checks": checks,
            "failures": failures,
            "failure_classes": failure_classes,
            "next_action": (failures[0]["class"] if failures else ""),
            "reasons": reasons,
            "checked_at": now_iso(),
        }

    def ensure_gate_repair_issues(self, gate: dict[str, Any], *, round_no: int) -> list[dict[str, Any]]:
        """把确定性的字段/结构缺陷转成现有 issue 队列，不把内部错误伪装成业务问题。"""
        added: list[dict[str, Any]] = []
        specs = {
            "baseline_present": ("product", "baseline", "需求基线缺少有效条目",
                                 "无法选择唯一的正式范围", "补充至少一条结构完整的需求条目"),
            "unique_scope": ("product", "scope", "需求条目存在重复或范围不唯一",
                             "同一需求出现多个版本会导致实现与验收分叉", "合并重复需求并确定唯一范围"),
            "explicit_coverage": ("product", "coverage", "用户明确要求尚未全部落实到需求条目",
                                  "验收会遗漏用户明确要求", "补充遗漏的明确需求条目"),
            "unique_decisions": ("product", "decision", "每项有效决定存在多个生效值",
                                 "同一决定出现多个值会导致实现任意分叉", "保留唯一生效值并归档被替换项"),
            "no_human_pending_decisions": ("product", "decision", "需求稿仍把普通取舍留给人工决定",
                                           "流程不会等待人工逐题裁决", "由协调者选定唯一默认值并写入正文与决定表"),
            "references_valid": ("product", "reference", "需求引用存在悬空编号",
                                 "需求追溯链断裂", "修正或移除不存在的需求编号引用"),
            "delivery_contract_valid": ("product", "delivery_contract", "交付契约字段或组合不合法",
                                        "无法据此冻结交付形态或验收入口",
                                        "返回协调者按显式字段补全/修正交付契约"),
            "handoff_ready": ("product", "decision", "存在已转交但仍与当前生效口径冲突的问题",
                              "产品行为未唯一，不能靠转交工程任务绕开需求阶段",
                              "替代或修正冲突假设，统一当前生效产品口径并重新审查"),
        }
        for failure in gate.get("failures") or []:
            if failure.get("class") != "repair_required":
                continue
            if failure.get("check") in {"issues_closed", "contradictory_behaviors", "hard_constraints"}:
                continue
            spec = specs.get(str(failure.get("check")))
            if spec is None:
                continue
            req_id, field_name, text, consequence, suggestion = spec
            if any(row.get("requirement_id") == req_id
                   and row.get("field") == field_name
                   and row.get("status") in {"open", "pending_verification"}
                   for row in self.issues):
                continue
            added.extend(self._ensure_issue(
                role_id="system", round_no=round_no, requirement_id=req_id,
                field_name=field_name, kind="gate_defect", text=text,
                consequence=consequence, suggestion=suggestion,
                severity="blocking", blocking=True,
                extra={"gate_check": failure.get("check"),
                       "gate_detail": failure.get("detail", "")}))
        return added

    # ---------- 发布与快照转换 ----------

    def publish(self, *, by: str = "agent_consensus") -> dict[str, Any]:
        gate = self.evaluate_gate()
        if not gate["passed"]:
            raise ContractError("REQUIREMENT_GATE_FAILED",
                                "需求基线未通过发布门禁：" + "；".join(gate["reasons"][:3]),
                                "baseline")
        self.status = "published"
        self.published_by = by
        self.published_at = now_iso()
        self.gate = gate
        return gate

    def to_snapshot(self, raw_text: str, *, snapshot_id: str = "REQSET-001") -> Any:
        from .snapshot import Snapshot, now_iso as snapshot_now

        items: list[dict[str, Any]] = []
        from .snapshot import merge_acceptance_duplicates

        acceptance_merges: list[dict[str, Any]] = []
        for row in self.requirements:
            if row.get("acceptance_merges"):
                acceptance_merges.extend(deepcopy(row.get("acceptance_merges") or []))
            row_acceptance = list(row.get("acceptance") or [])
            row_ids = list(row.get("acceptance_ids") or [])
            if not row_ids and row_acceptance:
                row_ids = acceptance_item_ids({**row, "acceptance": row_acceptance})
            kept_acceptance, kept_ids, row_merges = merge_acceptance_duplicates(
                row_acceptance, row_ids, requirement_id=str(row["id"]))
            if row_merges:
                acceptance_merges.extend(row_merges)
            item = {
                "id": row["id"], "type": "requirement", "text": row["text"],
                "priority": row.get("priority") or "should",
                "acceptance": kept_acceptance,
                "acceptance_ids": kept_ids,
                "source": {"section": "需求基线", "start_line": 0, "end_line": 0,
                           "excerpt": row["text"][:120], "baseline_id": self.baseline_id,
                           "baseline_version": self.version, "baseline_hash": self.hash},
                "name": row.get("name") or _short(row["text"]),
                "user_goal": row.get("user_goal") or row["text"],
                "actors": list(row.get("actors") or []),
                "preconditions": list(row.get("preconditions") or []),
                "trigger": row.get("trigger") or "",
                "normal_flow": list(row.get("normal_flow") or []),
                "exceptions": list(row.get("exceptions") or []),
                "rules": list(row.get("rules") or []),
                "sources": list(row.get("sources") or []),
                "decisions": list(row.get("decisions") or []),
                "assumptions": list(row.get("assumptions") or []),
            }
            items.append(item)
        c_index = 0
        for text in self.constraints:
            c_index += 1
            items.append({
                "id": f"C-{c_index:02d}", "type": "constraint", "text": text,
                "priority": "must", "acceptance": [],
                "source": {"section": "约束", "start_line": 0, "end_line": 0, "excerpt": text[:120]},
            })
        for goal in self.product.get("non_goals") or []:
            c_index += 1
            item_text = str(goal.get("item") or "").strip()
            if not item_text:
                continue
            if item_text.startswith(("不做", "不包含", "不支持", "不引入", "禁止", "禁用", "非目标", "不把", "不将")):
                text = item_text
            elif item_text.startswith("把"):
                text = f"不{item_text}"
            else:
                text = f"本版不包含：{item_text}"
            items.append({
                "id": f"C-{c_index:02d}", "type": "constraint", "text": text,
                "priority": "must", "acceptance": [f"确认首版不实现 {item_text}"],
                "source": {"section": "非目标", "start_line": 0, "end_line": 0,
                           "excerpt": goal.get("reason", "")[:120]},
            })
        product = deepcopy(self.product or {})
        if acceptance_merges:
            existing_merges = list(product.get("acceptance_merges") or [])
            existing_merges.extend(deepcopy(acceptance_merges))
            product["acceptance_merges"] = existing_merges
            budget_merges = list(self.budget.get("acceptance_merges") or [])
            budget_merges.extend(deepcopy(acceptance_merges))
            self.budget["acceptance_merges"] = budget_merges
        product["assumptions"] = deepcopy(self.effective_assumptions())
        product["decisions"] = deepcopy(self.decisions)
        product["decision_table"] = deepcopy(self.decision_table)
        product["history_suggestions"] = deepcopy(self.history_suggestions)
        product["fact_checks"] = deepcopy(self.fact_checks)
        product.setdefault("engineering_tasks", [])
        contract = product.get("delivery_contract")
        if not isinstance(contract, dict) or not contract:
            raise ContractError(
                "MISSING_DELIVERY_CONTRACT",
                "需求基线缺少交付契约；请返回需求协调者补全并完成审查，不能由快照阶段推断",
                "product.delivery_contract")
        contract = deepcopy(contract)
        if not contract.get("capability") or "decisions" not in contract:
            contract = normalize_delivery_contract(
                contract, idea=self.idea,
                platform=list(product.get("platform") or []),
                user_text=" ".join([self.idea, *self.constraints]))
        current_hash = self.hash
        current_roles = sorted({
            row["role"] for row in self.reviews
            if row.get("baseline_version") == self.version
            and row.get("baseline_hash") == current_hash})
        if contract.get("source") == "reviewed_default":
            contract["reviewed"] = bool(current_roles) and self.status == "published"
            contract["review_status"] = "reviewed" if contract["reviewed"] else "pending_review"
            contract["review"] = {
                "baseline_id": self.baseline_id,
                "baseline_version": self.version,
                "baseline_hash": current_hash,
                "reviewed_by": current_roles,
                "reviewed_at": self.published_at or now_iso(),
            } if contract["reviewed"] else {}
        else:
            contract["reviewed"] = False
            contract["review_status"] = "not_required"
            contract["review"] = {}
        product["delivery_contract"] = contract
        snapshot = Snapshot(
            snapshot_id=snapshot_id, version=self.version,
            status="draft", items=items, raw_text=raw_text,
            created_at=snapshot_now(), product=product,
        )
        snapshot.history = [{"version": self.version, "hash": snapshot.hash,
                             "reason": f"由需求基线 {self.baseline_id} v{self.version} 生成",
                             "actor": self.published_by or "agent_consensus",
                             "at": snapshot_now()}]
        return snapshot

    def _compact_requirement(self, row: dict[str, Any], *,
                             summary_only: bool = False) -> dict[str, Any]:
        if summary_only:
            keys = ("id", "name", "priority")
            return {key: deepcopy(row[key]) for key in keys
                    if key in row and row.get(key) not in (None, "", [], {})}
        keys = ("id", "name", "text", "user_goal", "priority", "actors",
                "preconditions", "external_dependencies", "trigger", "normal_flow",
                "exceptions", "rules", "acceptance", "acceptance_ids",
                "sources", "decisions", "assumptions")
        return {key: deepcopy(row[key]) for key in keys if key in row}

    def focused_requirement_ids(self, issues: list[dict[str, Any]],
                                groups: list[dict[str, Any]] | None = None) -> set[str]:
        """提取当前待处理问题及根因组直接涉及的需求编号集合，用于修订/诊断的局部上下文投影。"""
        known_req_ids = {str(row.get("id") or "") for row in self.requirements if row.get("id")}
        focused: set[str] = set()

        def _collect_ref(raw: Any) -> None:
            ref = str(raw or "").strip()
            if not ref:
                return
            base = ref.split(".", 1)[0]
            if base in known_req_ids:
                focused.add(base)

        def _collect_issue(issue: dict[str, Any]) -> None:
            if not isinstance(issue, dict):
                return
            _collect_ref(issue.get("requirement_id"))
            _collect_ref(issue.get("target_path"))
            _collect_ref(issue.get("target_ref"))
            for key in ("requirement_refs", "target_refs", "evidence_refs"):
                for item in (issue.get(key) or []):
                    _collect_ref(item)
            if str(issue.get("requirement_id") or "") == "product":
                dc = (self.product or {}).get("delivery_contract")
                if isinstance(dc, dict) and isinstance(dc.get("references"), dict):
                    for ref_val in dc["references"].values():
                        _collect_ref(ref_val)

        issue_by_id = {str(row.get("id") or ""): row for row in self.issues if isinstance(row, dict)}
        for issue in issues or []:
            _collect_issue(issue)
            for member_id in (issue.get("group_issue_ids") or []):
                member = issue_by_id.get(str(member_id))
                if member:
                    _collect_issue(member)
        for group in groups or []:
            if not isinstance(group, dict):
                continue
            for member_id in (group.get("issue_ids") or []):
                member = issue_by_id.get(str(member_id))
                if member:
                    _collect_issue(member)
            for report in (group.get("reports") or []):
                if isinstance(report, dict):
                    _collect_ref(report.get("requirement_id"))
        return focused

    def acceptance_catalog(self, issues: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, str]]]:
        """按当前问题关联的需求生成验收 ID—原文目录，供协调者逐字引用。"""
        req_ids: list[str] = []
        for issue in issues or []:
            if not isinstance(issue, dict):
                continue
            candidates: list[str] = [str(issue.get("requirement_id") or "")]
            candidates.extend(str(item) for item in (issue.get("requirement_refs") or []))
            candidates.extend(str(ref).split(".", 1)[0] for ref in (issue.get("target_refs") or []))
            for rid in candidates:
                if rid.startswith("R-") and rid not in req_ids:
                    req_ids.append(rid)
        if not req_ids:
            req_ids = [str(row.get("id") or "") for row in self.requirements if row.get("id")]
        catalog: dict[str, list[dict[str, str]]] = {}
        for rid in req_ids:
            row = next((item for item in self.requirements
                        if str(item.get("id") or "") == rid), None)
            if not row:
                continue
            ids = acceptance_item_ids(row)
            texts = [str(text) for text in (row.get("acceptance") or [])]
            catalog[rid] = [
                {"id": str(ids[index]) if index < len(ids) else "", "text": text}
                for index, text in enumerate(texts)
                if str(ids[index] if index < len(ids) else "").strip() or text.strip()
            ]
        return catalog

    def task_view_issue(self, issue: dict[str, Any], *,
                        include_closure: bool = True) -> dict[str, Any]:
        """单个问题的紧凑视图：不含旧诊断、失败历史和长篇历史记录。"""
        keys = ("id", "role", "round", "system", "requirement_id", "field", "kind",
                "category", "text", "consequence", "suggestion", "counterexample",
                "severity", "blocking", "target_refs", "requirement_refs", "rule_status",
                "rule_refs", "unique_expectation", "preconditions", "verification",
                "status", "fix_attempts", "revision_id", "target_path", "target_field",
                "target_ref", "origin", "related_issue_id", "root_cause_key",
                "closed_version", "constraint", "forbidden_subject", "candidate_id",
                "candidate_text", "evidence", "suggested_target", "objection_id",
                "left_ref", "left_text", "right_ref", "right_text", "evidence_refs",
                "group_id", "group_root_rule", "group_issue_ids")
        row = {key: deepcopy(issue[key]) for key in keys
               if key in issue and issue.get(key) not in (None, "", [], {})}
        if row.get("evidence_refs") and (row.get("field") == "acceptance" or any(
                ref.endswith(".acceptance") for ref in row.get("target_refs") or [])):
            evidence = self._acceptance_issue_evidence(row)
            if evidence:
                row["acceptance_evidence"] = evidence
        if include_closure:
            target_fields = list(issue.get("target_refs") or [])
            if not target_fields and issue.get("target_path"):
                target_fields = [str(issue.get("target_path"))]
            row["closure_conditions"] = {
                "issue_id": issue.get("id"),
                "original_problem": issue.get("text", ""),
                "counterexample": issue.get("counterexample", ""),
                "target_fields": target_fields,
                "how_to_verify": issue.get("verification") or issue.get("method") or "",
            }
        return row

    def _acceptance_issue_evidence(self, issue: dict[str, Any]) -> dict[str, Any]:
        """把引用还原为可逐项核对的验收原文，不从异议描述推断验收内容。"""
        evidence_refs = set(issue["evidence_refs"])
        target_id = issue.get("requirement_id")
        target = next((req for req in self.requirements if req.get("id") == target_id), {})
        current = list(target.get("acceptance") or [])
        cited_requirements = {ref.split(".", 1)[0] for ref in evidence_refs} - {target_id}
        comparisons = []
        for req in self.requirements:
            if req.get("id") in cited_requirements:
                other = list(req.get("acceptance") or [])
                comparisons.append({"requirement_id": req["id"], "acceptance": other,
                                    "exact_matches": [text for text in current if text in other]})
        revisions = []
        for revision in self.revisions:
            before, after = revision.get("before"), revision.get("after")
            if (revision.get("id") in evidence_refs and isinstance(after, dict)
                    and "acceptance" in after):
                revisions.append({"id": revision["id"], "requirement_id": revision.get("requirement_id"),
                                  "before": before.get("acceptance", []) if isinstance(before, dict) else [],
                                  "after": after["acceptance"]})
        if not comparisons and not revisions:
            return {}
        return {"current": current, "comparisons": comparisons, "revisions": deepcopy(revisions)}

    def task_view_draft(self, *, reference_only: bool = False,
                        focus_requirement_ids: set[str] | list[str] | None = None) -> dict[str, Any]:
        """当前生效内容的紧凑视图：保留业务字段，去掉历史、审查和预算。

        提供 focus_requirement_ids 时，仅对焦点需求保留完整字段，其余需求以精简索引呈现，
        避免局部修订/诊断时反复发送全量无关需求正文。
        """
        if reference_only:
            requirements = [{"id": row.get("id")} for row in self.requirements if row.get("id")]
            product = {}
            assumptions = []
            decisions = []
            issues = [{"id": row.get("id")} for row in self.issues if row.get("id")]
            revisions = [{"id": row.get("id")} for row in self.revisions if row.get("id")]
            table = {}
        else:
            focus_set = ({str(rid).strip() for rid in focus_requirement_ids if str(rid).strip()}
                         if focus_requirement_ids is not None else None)
            requirements = [
                self._compact_requirement(
                    row,
                    summary_only=(focus_set is not None and str(row.get("id") or "") not in focus_set),
                )
                for row in self.requirements
            ]
            product = {key: deepcopy(self.product[key]) for key in PRODUCT_FIELDS
                       if key in (self.product or {})}
            assumptions = [{
                key: deepcopy(row.get(key))
                for key in ("id", "text", "verify_by", "status", "superseded_by",
                            "superseded_version", "source")
                if key in row and (key in {"id", "text", "verify_by"}
                                   or row.get(key) not in (None, "", [], {}))
            } for row in self.effective_assumptions()]
            decisions = [{
                key: deepcopy(val) for key, val in row.items()
                if key in {"id", "scope", "choice", "reason", "policy"}
                or val not in (None, "", [], {})
            } for row in self.decisions if isinstance(row, dict)]
            issues = [{"id": row.get("id"), "status": row.get("status"),
                       "requirement_id": row.get("requirement_id")}
                      for row in self.issues if row.get("id")]
            revisions = [{"id": row.get("id")} for row in self.revisions if row.get("id")]
            table = deepcopy(self.decision_table or {})
        draft = {
            "baseline_id": self.baseline_id,
            "version": self.version,
            "hash": self.hash,
            "product": product,
            "requirements": requirements,
            "assumptions": assumptions,
            "decisions": decisions,
            "decision_table": table,
            "issues": issues,
            "revisions": revisions,
        }
        if not reference_only and self.conditions:
            draft["conditions"] = [deepcopy(row) for row in self.conditions
                                   if isinstance(row, dict)
                                   and row.get("status") not in {"satisfied", "dropped"}]
        volatile = {"at", "created_at", "reviewed_at", "published_at"}

        def clean(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: clean(item) for key, item in value.items()
                        if key not in volatile}
            if isinstance(value, list):
                return [clean(item) for item in value]
            return value

        return clean(draft)

    def revision_must_preserve(self, issue: dict[str, Any]) -> dict[str, Any]:
        requirement_id = str(issue.get("requirement_id") or "")
        row = next((item for item in self.requirements
                    if str(item.get("id")) == requirement_id), None)
        if row:
            constraints = {"requirement_id": requirement_id,
                           "rules": deepcopy(row.get("rules") or []),
                           "acceptance": deepcopy(row.get("acceptance") or []),
                           "exceptions": deepcopy(row.get("exceptions") or [])}
            if issue.get("gate_check") == "acceptance_decidable":
                items = _invalid_acceptance_items(row)
                invalid_ids = {item["id"] for item in items}
                constraints["acceptance"] = [text for item_id, text in
                                             zip(acceptance_item_ids(row), constraints["acceptance"])
                                             if item_id not in invalid_ids]
                constraints["acceptance_to_replace"] = items
            return constraints
        contract = (self.product or {}).get("delivery_contract")
        return {"requirement_id": requirement_id or "product",
                "delivery_contract": deepcopy(contract)}

    def affected_current_rules(self, issue: dict[str, Any]) -> dict[str, Any]:
        requirement_id = str(issue.get("requirement_id") or "")
        refs = [str(item) for item in (issue.get("target_refs") or [])
                if str(item).strip()]
        if issue.get("target_path"):
            refs.append(str(issue["target_path"]))
        result: dict[str, Any] = {}
        req_ids: list[str] = []
        for rid in [*[str(item) for item in (issue.get("requirement_refs") or [])],
                    requirement_id]:
            if rid.startswith("R-") and rid != "product" and rid not in req_ids:
                req_ids.append(rid)
        for ref in refs:
            base = ref.split(".", 1)[0]
            if base.startswith("R-") and base not in req_ids:
                req_ids.append(base)
        keep_keys = ("id", "name", "text", "user_goal", "rules", "acceptance",
                     "exceptions", "preconditions", "trigger", "normal_flow",
                     "actors", "external_dependencies")
        related: dict[str, dict[str, Any]] = {}
        for rid in req_ids:
            row = next((item for item in self.requirements
                        if str(item.get("id")) == rid), None)
            if not row:
                continue
            related[rid] = {key: deepcopy(row[key]) for key in keep_keys if key in row}
        if related:
            result["related_requirements"] = deepcopy(related)
        if requirement_id == "product" or any(ref == "product" or ref.startswith("product.")
                                              for ref in refs):
            result["product"] = {key: deepcopy(self.product[key])
                                 for key in PRODUCT_FIELDS if key in (self.product or {})}
        if any(ref.startswith("decision_table.") for ref in refs) or requirement_id == "product":
            result["decision_table"] = deepcopy(self.decision_table or {})
        if any(ref.startswith(("ASM-", "ASM:")) for ref in refs):
            asm_ids = {ref.split(".", 1)[0].split(":", 1)[-1] for ref in refs
                       if ref.startswith(("ASM-", "ASM:"))}
            result["assumptions"] = [
                {key: deepcopy(value) for key, value in item.items()
                 if key in {"id", "text", "verify_by", "status", "source"}}
                for item in self.effective_assumptions()
                if str(item.get("id") or "") in asm_ids]
        decision_ids = {ref.split(".", 1)[0].split(":", 1)[-1] for ref in refs
                        if ref.startswith(("BDEC-", "BDEC:"))}
        if decision_ids:
            result["decisions"] = [
                {key: deepcopy(value) for key, value in item.items()
                 if key in {"id", "scope", "choice", "reason", "policy", "status",
                            "satisfies", "superseded_by", "source"}}
                for item in self.decisions
                if str(item.get("id") or "") in decision_ids]
        return result

    def target_current_value(self, ref: str) -> Any:
        """按结构化引用返回当前生效值，区分 product、R-ID、decision_table 等实体。"""
        ref = str(ref or "").strip()
        if not ref:
            return None
        if ref == "product":
            return deepcopy(self.product or {})
        if ref.startswith("product."):
            current: Any = self.product or {}
            for part in ref.split(".")[1:]:
                if not isinstance(current, dict) or part not in current:
                    return None
                current = current[part]
            return deepcopy(current)
        if ref.startswith("decision_table."):
            return deepcopy((self.decision_table or {}).get(ref.split(".", 1)[1]))
        if ref.startswith(("ASM-", "ASM:")):
            body = ref.split(":", 1)[1] if ref.startswith("ASM:") else ref
            aid, _, field_name = body.partition(".")
            row = next((item for item in self.effective_assumptions()
                        if str(item.get("id") or "") == aid), None)
            if row is None:
                return None
            return deepcopy(row.get(field_name) if field_name else row)
        if ref.startswith(("BDEC-", "BDEC:")):
            body = ref.split(":", 1)[1] if ref.startswith("BDEC:") else ref
            did, _, field_name = body.partition(".")
            row = next((item for item in self.decisions
                        if str(item.get("id") or "") == did), None)
            if row is None:
                return None
            return deepcopy(row.get(field_name) if field_name else row)
        if ref.startswith("R-"):
            base, _, field = ref.partition(".")
            row = next((item for item in self.requirements
                        if str(item.get("id") or "") == base), None)
            if row is None:
                return None
            return deepcopy(row.get(field) if field else row)
        return deepcopy(self._read_target_path(ref))

    def task_view_verification(self, issues: list[dict[str, Any]], *,
                               idea: str = "") -> dict[str, Any]:
        """定向复核视图：仅分配问题、关闭条件、前后差异、影响规则和只读参考编号。"""
        assigned = [str(row.get("id")) for row in issues if row.get("id")]
        assigned_set = set(assigned)
        other_ids = sorted({str(row.get("id")) for row in self.issues
                            if row.get("id") and str(row.get("id")) not in assigned_set})
        cases: list[dict[str, Any]] = []
        revision_by_id = {str(row.get("id")): row for row in self.revisions
                          if isinstance(row, dict) and row.get("id")}

        def _diff_mapping(before: Any, after: Any) -> tuple[Any, Any]:
            if not isinstance(before, dict) or not isinstance(after, dict):
                return deepcopy(before), deepcopy(after)
            if before == after:
                return {}, {}
            b_diff: dict[str, Any] = {}
            a_diff: dict[str, Any] = {}
            for key in sorted(set(before) | set(after)):
                b_val = before.get(key)
                a_val = after.get(key)
                if b_val == a_val:
                    continue
                if key == "delivery_contract" and isinstance(b_val, dict) and isinstance(a_val, dict):
                    sub_b, sub_a = _diff_mapping(b_val, a_val)
                    if sub_b or sub_a:
                        b_diff[key] = sub_b
                        a_diff[key] = sub_a
                else:
                    if key in before:
                        b_diff[key] = deepcopy(b_val)
                    if key in after:
                        a_diff[key] = deepcopy(a_val)
            return b_diff, a_diff

        def _compact_revision(revision: dict[str, Any], *,
                              include_snapshots: bool = True) -> dict[str, Any]:
            base_keys = (
                "id", "issue_id", "requirement_id", "action",
                "changed_fields", "reason", "version_before",
                "baseline_version", "baseline_hash",
            )
            detail_keys = (
                "assumption_updates", "decision_updates", "decision_table",
                "acceptance_changes", "acceptance_mapping", "acceptance_review",
                "acceptance_control", "unchanged_refs", "conditions",
                "new_requirement", "target_refs", "requirement_refs",
            )
            keys = base_keys + detail_keys if include_snapshots else base_keys
            compact = {
                key: deepcopy(revision.get(key))
                for key in keys
                if key in revision and revision.get(key) not in (None, "", [], {})
            }
            if include_snapshots and ("product_before" in revision or "product_after" in revision):
                p_before, p_after = _diff_mapping(revision.get("product_before"),
                                                  revision.get("product_after"))
                if p_before or p_after:
                    compact["product_before"] = p_before
                    compact["product_after"] = p_after
            return compact

        def _compact_req_snapshot(before: Any, after: Any,
                                  changed_fields: list[Any] | None) -> tuple[Any, Any]:
            if isinstance(before, dict) and isinstance(after, dict):
                keep = {"id", "name"}
                for item in (changed_fields or []):
                    if isinstance(item, str) and item.strip():
                        keep.add(item.strip())
                for key in set(before) | set(after):
                    if before.get(key) != after.get(key):
                        keep.add(key)
                return (
                    {k: deepcopy(before[k]) for k in sorted(keep) if k in before},
                    {k: deepcopy(after[k]) for k in sorted(keep) if k in after},
                )
            return deepcopy(before), deepcopy(after)

        for issue in issues:
            group = self.group_for_issue(str(issue.get("id") or "")) or {}
            group_ids = {str(issue.get("id") or "")}
            group_ids.update(str(item) for item in (group.get("issue_ids") or []))
            group_ids.update(str(item) for item in (issue.get("group_issue_ids") or []))
            group_revisions: list[dict[str, Any]] = []
            for candidate in self.revisions:
                if not isinstance(candidate, dict):
                    continue
                covered = {str(item) for item in (candidate.get("covered_issue_ids") or [])}
                if (str(candidate.get("issue_id") or "") in group_ids
                        or covered & group_ids):
                    group_revisions.append(candidate)
            revision = revision_by_id.get(str(issue.get("revision_id") or ""))
            if revision is not None and revision not in group_revisions:
                group_revisions.append(revision)
            revision = group_revisions[-1] if group_revisions else revision
            latest_version = revision.get("baseline_version") if isinstance(revision, dict) else self.version
            compact_revision = _compact_revision(revision, include_snapshots=True) if isinstance(revision, dict) else None
            revision_before, revision_after = (
                _compact_req_snapshot(revision.get("before"), revision.get("after"),
                                      revision.get("changed_fields"))
                if isinstance(revision, dict) else (None, None)
            )
            revision_entries: list[dict[str, Any]] = []
            for entry in group_revisions:
                is_current = (entry is revision
                              or (latest_version is not None
                                  and entry.get("baseline_version") == latest_version))
                entry_row: dict[str, Any] = {
                    "revision": _compact_revision(entry, include_snapshots=is_current),
                }
                if is_current:
                    e_before, e_after = _compact_req_snapshot(
                        entry.get("before"), entry.get("after"), entry.get("changed_fields"))
                    if e_before is not None:
                        entry_row["requirement_before"] = e_before
                    if e_after is not None:
                        entry_row["requirement_after"] = e_after
                revision_entries.append(entry_row)
            target_refs = [str(ref) for ref in (issue.get("target_refs") or [])
                           if str(ref).strip()]
            if issue.get("target_path") and str(issue.get("target_path")) not in target_refs:
                target_refs.append(str(issue.get("target_path")))
            target_current = {ref: self.target_current_value(ref) for ref in target_refs}
            must_preserve = self.revision_must_preserve(issue)
            affected_rules = self.affected_current_rules(issue)
            if "product.delivery_contract" in target_current:
                if isinstance(must_preserve, dict) and "delivery_contract" in must_preserve:
                    must_preserve = {
                        "requirement_id": must_preserve.get("requirement_id") or "product",
                        "preserved_ref": "product.delivery_contract",
                    }
                if isinstance(affected_rules.get("product"), dict) and "delivery_contract" in affected_rules["product"]:
                    affected_rules["product"] = {
                        key: val for key, val in affected_rules["product"].items()
                        if key != "delivery_contract"
                    }
            issue_view = self.task_view_issue(issue, include_closure=False)
            for drop_key in ("suggestion", "consequence", "severity", "role", "round",
                             "closed_version", "group_id", "group_root_rule", "group_issue_ids"):
                issue_view.pop(drop_key, None)
            closure = self.task_view_issue(issue, include_closure=True)["closure_conditions"]
            case_row: dict[str, Any] = {
                "issue": issue_view,
                "closure_conditions": {
                    **closure,
                    "must_preserve": must_preserve,
                },
                "revision": compact_revision,
                "revision_ids": [str(entry.get("id")) for entry in group_revisions
                                 if entry.get("id")],
                "revisions": revision_entries,
                "requirement_before": revision_before,
                "requirement_after": revision_after,
                "target_current_values": target_current,
                "affected_current_rules": affected_rules,
                "group_id": group.get("id"),
                "group_issue_ids": list(group.get("issue_ids") or []),
                "group_counterexamples": list(deepcopy(group.get("counterexamples") or [])),
                "group_reports": [
                    {key: deepcopy(row.get(key)) for key in
                     ("id", "role", "requirement_id", "field", "text",
                      "counterexample", "consequence", "suggestion")
                     if key in row}
                    for row in (group.get("reports") or []) if isinstance(row, dict)
                ],
            }
            cases.append(case_row)
        draft = self.task_view_draft(reference_only=True)
        return {
            "task_view": "verification",
            "idea": idea,
            "cases": cases,
            "issue_ids": assigned,
            "baseline_version": self.version,
            "baseline_hash": self.hash,
            "requirement_draft": draft,
            "other_issue_ids_readonly": other_ids,
            "readonly_reference_note": (
                "other_issue_ids_readonly 中的编号仅作为只读参考，不在本批复核范围，"
                "不得顺手复核、修改或返回其结论。"),
        }

    def to_agent_json(self) -> dict[str, Any]:
        """给模型与缓存使用的确定性视图：递归去掉时间戳等易变字段。"""
        volatile = {"at", "created_at", "reviewed_at", "published_at"}

        def clean(value: Any) -> Any:
            if isinstance(value, dict):
                return {key: clean(item) for key, item in value.items()
                        if key not in volatile}
            if isinstance(value, list):
                return [clean(item) for item in value]
            return deepcopy(value)

        return clean({
            "baseline_id": self.baseline_id,
            "version": self.version,
            "hash": self.hash,
            "idea": self.idea,
            "constraints": list(self.constraints),
            "product": self.product,
            "requirements": self.requirements,
            "assumptions": self.effective_assumptions(),
            "conditions": self.conditions,
            "decisions": self.decisions,
            "decision_table": self.decision_table,
            "history_suggestions": self.history_suggestions,
            "role_docs": self.role_docs,
            "issues": self.issues,
            "revisions": self.revisions,
            "reviews": self.reviews,
        })

    # ---------- 序列化 ----------

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "baseline_id": self.baseline_id,
            "version": self.version,
            "hash": self.hash,
            "status": self.status,
            "idea": self.idea,
            "constraints": deepcopy(self.constraints),
            "product": deepcopy(self.product),
            "requirements": deepcopy(self.requirements),
            "assumptions": deepcopy(self.assumptions),
            "decisions": deepcopy(self.decisions),
            "decision_table": deepcopy(self.decision_table),
            "history_suggestions": deepcopy(self.history_suggestions),
            "role_docs": deepcopy(self.role_docs),
            "conditions": deepcopy(self.conditions),
            "issues": deepcopy(self.issues),
            "revisions": deepcopy(self.revisions),
            "reviews": deepcopy(self.reviews),
            "actions": list(self.actions),
            "budget": deepcopy(self.budget),
            "published_by": self.published_by,
            "published_at": self.published_at,
            "gate": deepcopy(self.gate),
            "stop_reason": self.stop_reason,
            "constraint_review_candidates": deepcopy(self.constraint_review_candidates),
            "fact_checks": deepcopy(self.fact_checks),
            "issue_backlog": deepcopy(self.issue_backlog),
            "issue_groups": deepcopy(self.issue_groups),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Baseline":
        if not isinstance(payload, dict):
            raise ContractError("INVALID_BASELINE", "需求基线必须是对象", "baseline")
        baseline = cls(
            idea=str(payload.get("idea") or ""),
            constraints=list(payload.get("constraints") or []),
            product=deepcopy(payload.get("product") or {}),
            requirements=deepcopy(payload.get("requirements") or []),
            assumptions=deepcopy(payload.get("assumptions") or []),
            decisions=deepcopy(payload.get("decisions") or []),
            decision_table=deepcopy(payload.get("decision_table") or {}),
            history_suggestions=deepcopy(payload.get("history_suggestions") or []),
            role_docs=deepcopy(payload.get("role_docs") or {}),
            conditions=deepcopy(payload.get("conditions") or []),
            issues=deepcopy(payload.get("issues") or []),
            revisions=deepcopy(payload.get("revisions") or []),
            reviews=deepcopy(payload.get("reviews") or []),
            actions=list(payload.get("actions") or []),
            version=int(payload.get("version") or 1),
            status=str(payload.get("status") or "draft"),
            baseline_id=str(payload.get("baseline_id") or "BL-001"),
            published_by=payload.get("published_by"),
            published_at=payload.get("published_at"),
            gate=deepcopy(payload.get("gate")),
            stop_reason=str(payload.get("stop_reason") or ""),
            constraint_review_candidates=deepcopy(
                payload.get("constraint_review_candidates") or []),
            fact_checks=deepcopy(payload.get("fact_checks") or []),
            issue_backlog=deepcopy(payload.get("issue_backlog") or []),
            issue_groups=deepcopy(payload.get("issue_groups") or []),
            budget=deepcopy(payload.get("budget") or {
                "review_rounds": 0, "revision_calls": 0, "verification_calls": 0,
                "limit": 3, "exhausted": False,
            }),
        )
        baseline.ensure_issue_targets()
        return baseline


REQUIRED_CHANGE_FIELDS = tuple(
    key for key in REQUIREMENT_FIELDS if key not in {"id", "sources"}
)

STOP_REASONS = (
    "initial_draft_invalid", "patch_rejected", "verification_failed",
    "no_progress", "budget_exhausted", "provider_error",
    "environment_blocked", "awaiting_approval",
)

CORE_ISSUE_FIELDS = {
    "acceptance", "exceptions", "flow", "scope", "constraint", "condition",
    "precondition", "dependency", "delivery", "delivery_contract", "error",
    "error_semantics", "input", "output", "interface", "interfaces",
}
_CORE_ISSUE_HINT = re.compile(
    r"输入|输出|返回|错误|退出码|异常|交付|入口|接口|字段|验收|互斥|"
    r"唯一|不一致|矛盾|冲突|行为", re.I)
_OPPOSITE_ACTIONS = (
    "保存", "显示", "允许", "接受", "创建", "更新", "执行", "通过", "通知",
    "记录", "校验", "删除", "支付", "返回",
)
_OPPOSITE_PAIRS = (
    ("成功", "失败"), ("接受", "拒绝"), ("允许", "禁止"), ("通过", "驳回"),
    ("返回错误", "正常保存"), ("报错", "成功保存"), ("保存", "不保存"),
    ("显示", "不显示"), ("允许", "不允许"),
)


_CONDITION_FIELD_RE = re.compile(
    r"(?<![A-Za-z0-9_])(delivery|launch|entry|allows_backend|allows_network|offline|"
    r"allows_external_dependencies)\s*[=:：]\s*([^\s,，。；;、/）)]+)")
_CONDITION_BOOL_MAP = {"true": True, "false": False}


def _condition_expected(field: str, raw: str) -> Any:
    value = raw.strip().strip("'\"`")
    if field in {"allows_backend", "allows_network", "offline",
                 "allows_external_dependencies"}:
        return _CONDITION_BOOL_MAP.get(value.lower(), value)
    if field == "delivery":
        return DELIVERY_MODE_ALIASES.get(value.lower(), value.lower())
    if field in {"launch", "entry", "delivery"}:
        return value.lower() if field == "launch" else value.replace("\\", "/")
    return value


def evaluate_internal_condition(text: str, product: dict[str, Any] | None) -> dict[str, Any]:
    """评估描述交付契约/内部一致性的条件；外部依赖不在此自动满足。"""
    raw = str(text or "")
    if "delivery_contract" not in raw and "交付契约" not in raw:
        return {"internal": False, "satisfied": False, "checks": []}
    contract = (product or {}).get("delivery_contract") if isinstance(product, dict) else None
    if not isinstance(contract, dict) or not contract:
        return {"internal": True, "satisfied": False, "checks": [
            {"check": "delivery_contract 存在", "passed": False, "actual": None}]}
    checks: list[dict[str, Any]] = []
    for match in _CONDITION_FIELD_RE.finditer(raw):
        field = match.group(1)
        expected = _condition_expected(field, match.group(2))
        actual = contract.get(field)
        if field == "entry" and isinstance(actual, str) and isinstance(expected, str):
            passed = actual.replace("\\", "/").lower() == expected.replace("\\", "/").lower()
        elif isinstance(expected, bool) or isinstance(actual, bool):
            passed = actual is expected or actual == expected
        else:
            passed = str(actual or "").lower() == str(expected or "").lower()
        checks.append({"check": f"{field}={expected!r}", "passed": passed,
                       "expected": expected, "actual": actual})
    if re.search(r"(?:delivery_contract|交付契约)[^。；;\n]{0,40}", raw):
        if re.search(r"\bstatic\b|静态", raw, re.I):
            actual_cap = contract.get("capability")
            passed = actual_cap == "static_web" or (
                contract.get("allows_backend") is False
                and contract.get("delivery") in {"single_file", "multi_file"})
            checks.append({"check": "静态页面交付", "passed": bool(passed),
                           "expected": "static_web", "actual": actual_cap})
        if re.search(r"(?:^|[/=:：\s])file(?:[/=:：\s]|$)", raw):
            actual = contract.get("launch")
            checks.append({"check": "launch=file", "passed": actual == "file",
                           "expected": "file", "actual": actual})
        if "index.html" in raw:
            actual = contract.get("entry")
            checks.append({"check": "entry=index.html", "passed": actual == "index.html",
                           "expected": "index.html", "actual": actual})
    if re.search(r"source\s*(?:不再为|不是|!=|≠)\s*user_requirement", raw, re.I) or \
            re.search(r"source[^。；;\n]{0,12}不再[^。；;\n]{0,6}user_requirement", raw, re.I):
        target_field = "allows_backend" if "allows_backend" in raw else None
        decisions = [row for row in contract.get("decisions") or []
                     if isinstance(row, dict)
                     and (target_field is None or row.get("field") == target_field)]
        passed = bool(decisions) and all(
            row.get("source") != "user_requirement" for row in decisions)
        checks.append({"check": "来源不再冒用 user_requirement", "passed": passed,
                       "expected": "!= user_requirement",
                       "actual": [{row.get("field"): row.get("source")} for row in decisions]})
    if re.search(r"无[『「\"']?待人工裁决|保留少数意见", raw):
        pending = [
            value for value in ([*(product or {}).get("decision_table", {}).values()])
            if isinstance(value, str)
            and re.search(r"待人工裁决|保留少数意见待裁决", value)
        ]
        checks.append({"check": "无待人工裁决残留", "passed": not pending,
                       "expected": [], "actual": pending})
    if not checks:
        return {"internal": True, "satisfied": False, "checks": [
            {"check": "内部条件缺少可计算字段", "passed": False, "actual": raw[:200]}]}
    return {"internal": True, "satisfied": all(row["passed"] for row in checks),
            "checks": checks}


def _core_issue(issue: dict[str, Any]) -> bool:
    if issue.get("blocking"):
        return True
    if issue.get("field") in CORE_ISSUE_FIELDS or issue.get("kind") in CORE_ISSUE_FIELDS:
        return True
    text = " ".join(str(issue.get(key) or "") for key in ("text", "consequence", "suggestion"))
    return bool(_CORE_ISSUE_HINT.search(text))


_NEGATION_MODAL = r"(?:再|会|能|得|被|可|可以|允许|应当|应|直接|自动|立即|继续|进行|予以|要求|支持|提供|愿意|需要)?"


def _negated_action(action: str, text: str) -> bool:
    if re.search(rf"(?:不|禁止|不得|拒绝|无法|不能|不要|未|没有){_NEGATION_MODAL}{re.escape(action)}", text):
        return True
    if action == "不保存":
        return "不保存" in text
    return bool(re.search(rf"{re.escape(action)}[^，,。；;]{{0,4}}(?:被拒绝|被禁止|失败|不可用|关闭)", text))


def _mutually_exclusive(left: str, right: str) -> bool:
    a, b = str(left or "").strip(), str(right or "").strip()
    if not a or not b or a == b:
        return False
    if not (a in b or b in a or shares_topic(a, b)):
        return False
    for action in _OPPOSITE_ACTIONS:
        if action in a and action in b:
            if _negated_action(action, a) != _negated_action(action, b):
                return True
    for positive, negative in _OPPOSITE_PAIRS:
        a_pos, a_neg = positive in a, negative in a
        b_pos, b_neg = positive in b, negative in b
        if ((a_pos and not a_neg and b_neg and not b_pos)
                or (a_neg and not a_pos and b_pos and not b_neg)):
            return True
    return False
