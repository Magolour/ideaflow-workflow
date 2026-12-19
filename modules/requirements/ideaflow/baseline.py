"""需求基线闭环：围绕同一份需求稿审查、修订、复核，通过门禁后自动发布。

讨论阶段不再要求人工逐题答复。所有取舍由协调者按统一策略处理，但硬约束
不能被改写；任何接受或反驳的异议都必须经过独立复核与内容绑定。
"""

from __future__ import annotations

import os
import re
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from .constraints import assess_constraint, forbidden_subjects, introduces_subject, shares_topic
from .contracts import ContractError
from .storage import content_hash, now_iso

REQUIRED_REVIEW_ROLES = ("ba", "user", "tech", "innovation", "risk", "skeptic")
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


def _bool_field(raw: dict[str, Any], key: str, path: str) -> bool | None:
    if key not in raw or raw.get(key) is None:
        return None
    value = raw[key]
    if not isinstance(value, bool):
        raise ContractError(
            "INVALID_FIELD", f"{key} 必须是布尔值（true/false），不能是 {type(value).__name__}",
            f"{path}.{key}")
    return value


def _rel_entry(value: Any, path: str) -> str:
    text = _text(value, path, required=False)
    if not text:
        return ""
    if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text) or ".." in text.replace("\\", "/").split("/"):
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
    mapping = _DELIVERY_FIELD_EVIDENCE.get(field) or {}
    if field == "entry":
        return bool(str(value or "").lower() and str(value).lower() in text)
    if field == "required_artifacts":
        return bool(value) and all(str(item).lower() in text for item in value)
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
                                    f"不支持的启动方式：{value!r}（允许 {list(LAUNCH_MODES)}）",
                                    f"{path}.launch")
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
        raise ContractError("INVALID_ENUM", f"不支持的启动方式：{raw.get('launch')!r}",
                            f"{path}.launch")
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
        "acceptance": _text_list(row.get("acceptance"), f"{base}.acceptance"),
        "sources": _text_list(row.get("sources"), f"{base}.sources") or ["idea"],
        "decisions": _text_list(cleaned_decisions, f"{base}.decisions"),
        "assumptions": _text_list(row.get("assumptions"), f"{base}.assumptions"),
    }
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


def _normalize_decision_table(raw: Any, requirements: list[dict[str, Any]],
                              product: dict[str, Any],
                              assumptions: list[dict[str, Any]]) -> dict[str, str]:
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
        if key in source and str(source.get(key) or "").strip():
            table[key] = _text(source[key], f"decision_table.{key}")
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
    for text in explicit:
        if not _covered(text, requirements):
            requirements.append(normalize_requirement({
                "text": text, "name": _short(text), "user_goal": text,
                "actors": list(product.get("target_users") or ["普通用户"]),
                "trigger": f"用户发起「{_short(text)}」相关操作",
                "normal_flow": [text], "sources": ["explicit:idea"],
            }, req_id=f"R-{len(requirements) + 1:02d}", index=len(requirements)))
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
    baseline = Baseline(
        idea=idea.strip(), constraints=all_constraints, product=product,
        requirements=requirements, assumptions=assumptions, decisions=decisions,
        decision_table=_normalize_decision_table(raw.get("decision_table"),
                                                 requirements, product, assumptions),
        history_suggestions=history,
    )
    actions = raw.get("actions") if isinstance(raw.get("actions"), list) else []
    baseline.actions = [str(item) for item in actions if str(item).strip()]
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
        decision_id = ref.split(":", 1)[-1] if ":" in ref else ref
        row = next((item for item in draft.get("decisions") or []
                    if isinstance(item, dict) and item.get("id") == decision_id), None)
        return row is not None
    if ref.startswith("decision_table."):
        return ref.split(".", 1)[1] in (draft.get("decision_table") or {})
    if ref.startswith("ASM-") or ref.startswith("ASM:"):
        asm_id, _, field_name = ref.partition(".")
        asm_id = asm_id.split(":", 1)[-1] if asm_id.startswith("ASM:") else asm_id
        row = next((item for item in draft.get("assumptions") or []
                    if isinstance(item, dict) and item.get("id") == asm_id), None)
        if row is None:
            return False
        return (not field_name) or field_name in row
    return False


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
        ref = item.strip()
        if allowed_bare and ref in allowed_bare:
            pass
        elif draft is not None:
            if not _draft_path_exists(draft, ref):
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
    for index, row in enumerate(rows):
        path = f"issues[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "审查问题必须是对象", path)
        requirement_id = str(row.get("requirement_id") or row.get("target") or "").strip()
        if not requirement_id:
            requirement_id = "product"
        if requirement_id not in known:
            if requirement_id.startswith(("CLM-", "OPT-", "OBJ-", "Q-")):
                fallback_ids = sorted(item for item in known if item != "product")
                requirement_id = fallback_ids[0] if fallback_ids else "product"
            else:
                raise ContractError("UNKNOWN_REQUIREMENT",
                                    f"问题引用了不存在的需求 {requirement_id}",
                                    f"{path}.requirement_id")
        text = _text(row.get("text"), f"{path}.text")
        consequence = _text(row.get("consequence") or row.get("impact"), f"{path}.consequence")
        suggestion = (_text(row.get("suggestion") or row.get("fix") or row.get("recommendation"),
                            f"{path}.suggestion", required=False)
                      or f"按问题修订：{text}")
        severity = _severity(row.get("severity"), row.get("blocking"))
        field_name = _text(row.get("field") or "general", f"{path}.field")
        category = _issue_category(row, path)
        draft = context.get("requirement_draft") or {}
        canonical_path = _canonical_issue_path(requirement_id, field_name)
        raw_targets = row.get("target_refs")
        if raw_targets in (None, [], ""):
            if canonical_path and (not draft or _draft_path_exists(draft, canonical_path)):
                target_refs = [canonical_path]
            else:
                target_refs = [requirement_id]
        else:
            target_refs = _validate_ref_list(raw_targets, f"{path}.target_refs",
                                             draft=draft if draft else None)
        raw_reqs = row.get("requirement_refs")
        if raw_reqs in (None, [], ""):
            requirement_refs = [requirement_id]
        else:
            requirement_refs = _validate_ref_list(
                raw_reqs, f"{path}.requirement_refs",
                allowed_bare=known, draft=None)
        for ref in requirement_refs:
            if ref not in known:
                raise ContractError("UNKNOWN_REQUIREMENT",
                                    f"问题引用了不存在的需求 {ref}",
                                    f"{path}.requirement_refs",
                                    expected=sorted(known),
                                    actual_type=type(ref).__name__, value=ref)
        counterexample = _text(row.get("counterexample") or row.get("evidence_text"),
                               f"{path}.counterexample", required=False)
        evidence_raw = row.get("evidence_refs")
        if evidence_raw is None and isinstance(row.get("evidence"), list):
            evidence_raw = row.get("evidence")
        evidence_refs = _text_list(evidence_raw, f"{path}.evidence_refs")
        if not counterexample and not evidence_refs:
            raise ContractError(
                "EVIDENCE_REQUIRED",
                "新增问题必须给出具体反例或可核对证据（counterexample 或 evidence_refs）",
                f"{path}.counterexample", expected="concrete counterexample or evidence_refs")
        evidence_known = set(known)
        for claim in context.get("claims") or []:
            if isinstance(claim, dict) and claim.get("id"):
                evidence_known.add(str(claim["id"]))
        if draft:
            for decision in draft.get("decisions") or []:
                if isinstance(decision, dict) and decision.get("id"):
                    evidence_known.add(str(decision["id"]))
            for assumption in draft.get("assumptions") or []:
                if isinstance(assumption, dict) and assumption.get("id"):
                    evidence_known.add(str(assumption["id"]))
        for index, ref in enumerate(evidence_refs):
            if ref in evidence_known or (draft and _draft_path_exists(draft, ref)):
                continue
            raise ContractError("UNKNOWN_EVIDENCE_REF",
                                f"证据引用不存在：{ref}", f"{path}.evidence_refs[{index}]",
                                expected="existing claim/requirement/decision ref",
                                actual_type=type(ref).__name__, value=ref)
        # 阻断由程序按类别与已验证引用决定，不直接采信模型自报 severity/blocking。
        blocking = category == "requirement_defect"
        if category in {"optional_enhancement", "implementation_risk"}:
            blocking = False
        issues.append({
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
        })
    return {"role": role_id, "issues": issues}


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
        if action not in {"add", "update", "remove"}:
            raise ContractError("INVALID_ENUM", "假设更新 action 必须是 add/update/remove", f"{row_path}.action")
        item: dict[str, Any] = {"action": action}
        if action in {"update", "remove"}:
            item["id"] = _text(row.get("id"), f"{row_path}.id")
        else:
            item["id"] = str(row.get("id") or "").strip()
        if action in {"add", "update"}:
            item["text"] = _text(row.get("text"), f"{row_path}.text")
            item["verify_by"] = _text(row.get("verify_by"), f"{row_path}.verify_by", required=False) or "在实现或验收前验证"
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
        if action in {"add", "update"}:
            item["scope"] = _text(row.get("scope"), f"{row_path}.scope")
            item["choice"] = _text(row.get("choice"), f"{row_path}.choice")
            item["reason"] = _text(row.get("reason"), f"{row_path}.reason")
            policy = str(row.get("policy") or "default")
            item["policy"] = policy if policy in POLICIES else "default"
            item["decision_key"] = str(row.get("decision_key") or "").strip()
            item["requirement_id"] = str(row.get("requirement_id") or "")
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
    draft_payload = context.get("requirement_draft") or {}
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
        requirement_id = str(row.get("requirement_id") or "").strip()
        changes = row.get("changes") or {}
        if changes is not None and not isinstance(changes, dict):
            raise ContractError("INVALID_FIELD", "changes 必须是对象", f"{path}.changes")
        changes = dict(changes or {})
        # 来源/身份由程序维护；模型即便在修订里填写 sources 也不能改写来源。
        changes.pop("sources", None)
        product_changes = row.get("product_changes") or {}
        if not isinstance(product_changes, dict):
            raise ContractError("INVALID_FIELD", "product_changes 必须是对象", f"{path}.product_changes")
        product_changes = dict(product_changes)
        bad_product = [key for key in product_changes if key not in PRODUCT_FIELDS]
        if bad_product:
            raise ContractError("INVALID_FIELD", f"不支持修改产品字段 {bad_product[0]}",
                                f"{path}.product_changes.{bad_product[0]}")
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
                if not target:
                    blob = _change_text(req_part)
                    mentioned: set[str] = set()
                    for match in re.finditer(r"(?<![A-Z0-9])R-?0*(\d{1,2})(?!\d)", blob):
                        candidate = f"R-{int(match.group(1)):02d}"
                        if candidate in requirement_ids:
                            mentioned.add(candidate)
                    if not mentioned:
                        mentioned = {rid for rid in requirement_ids
                                     if re.search(rf"(?<![A-Z0-9]){re.escape(rid)}(?!\d)", blob)}
                    if len(mentioned) == 1:
                        target = next(iter(mentioned))
                if target:
                    requirement_id = target
                    changes = req_part
                else:
                    raise ContractError(
                        "INVALID_FIELD",
                        f"product 修订不能包含需求字段 {'、'.join(sorted(req_part))}"
                        f"（issue={issue_id}）；请按问题所属需求编号（R-01 等）拆成对应修订，"
                        "product 只能修改产品字段",
                        f"{path}.changes")
            else:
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
        decision_table = row.get("decision_table") or {}
        if not isinstance(decision_table, dict):
            raise ContractError("INVALID_FIELD", "decision_table 必须是对象", f"{path}.decision_table")
        decision_table = {
            str(key).strip(): _text(value, f"{path}.decision_table.{key}")
            for key, value in decision_table.items()
            if str(key).strip()
            and str(draft_decision_table.get(str(key).strip()) or "") != str(_text(value, f"{path}.decision_table.{key}"))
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
        requirement_refs = _validate_ref_list(
            raw_requirement_refs, f"{path}.requirement_refs",
            allowed_bare=requirement_ids | {"product"}, draft=draft_for_refs)
        for ref in requirement_refs:
            if ref not in requirement_ids and ref != "product":
                raise ContractError("UNKNOWN_REQUIREMENT",
                                    f"修订保护的用户要求不存在：{ref}",
                                    f"{path}.requirement_refs")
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
            "product_changes": product_changes,
            "assumption_updates": _normalize_assumption_updates(
                row.get("assumption_updates"), f"{path}.assumption_updates"),
            "decision_updates": _normalize_decision_updates(
                row.get("decision_updates"), f"{path}.decision_updates"),
            "decision_table": decision_table,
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
        })
    missing = sorted(issue_ids - {row["issue_id"] for row in revisions})
    if issue_ids and missing:
        raise ContractError("INCOMPLETE_REVISION",
                            "修订未处理全部给定问题：" + "、".join(missing), "revisions")
    return {"revisions": revisions}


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
    known = set(context.get("issue_ids") or [])
    checks: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        path = f"checks[{index}]"
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "复核项必须是对象", path)
        issue_id = _text(row.get("issue_id") or row.get("issue"), f"{path}.issue_id")
        if known and issue_id not in known:
            raise ContractError("UNKNOWN_ISSUE", f"引用了不存在的问题 {issue_id}", f"{path}.issue_id")
        verified = row.get("verified")
        if not isinstance(verified, bool):
            raise ContractError("INVALID_FIELD", "verified 必须是布尔值", f"{path}.verified")
        checks.append({
            "issue_id": issue_id,
            "verified": verified,
            "note": _text(row.get("note"), f"{path}.note", required=False),
        })
    return {"role": role_id, "checks": checks}


def is_valid_acceptance(value: Any) -> bool:
    text = str(value or "").strip()
    if len(text) < 8:
        return False
    if GENERIC_ACCEPTANCE.search(text):
        return False
    if re.search(r"\bR-\d{2}\b", text) and re.search(r"验收|合集|子需求|等价于", text):
        return True
    return bool(OBSERVABLE_HINT.search(text))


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
                for row in self.assumptions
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

    def add_reviews_for_all(self, *, round_no: int = 1,
                            roles: tuple[str, ...] = REQUIRED_REVIEW_ROLES) -> None:
        for role in roles:
            if any(row["role"] == role and row.get("baseline_version") == self.version
                   and row.get("baseline_hash") == self.hash for row in self.reviews):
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
            "target_field": field_name,
            "target_path": _canonical_issue_path(requirement_id, field_name),
            "target_refs": target_refs,
            "requirement_refs": requirement_refs,
            "counterexample": str(item.get("counterexample") or ""),
            "evidence_refs": list(item.get("evidence_refs") or []),
            "verification": str(item.get("verification") or ""),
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
        self.reviews.append({
            "role": role_id, "round": round_no, "baseline_version": version,
            "baseline_hash": digest, "issue_ids": [row["id"] for row in added],
            "reviewed_at": now_iso(), "verdict": "issues" if added else "clean",
        })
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
            if not req.get("acceptance") or not all(is_valid_acceptance(x) for x in req["acceptance"]):
                added.extend(self._ensure_issue(
                    role_id=role_id, round_no=round_no, requirement_id=req_id,
                    field_name="acceptance", kind="acceptance", text="缺少可判定的验收条件",
                    consequence="无法按可观察结果判断该需求是否完成",
                    suggestion="补充带输入/操作与可观察预期结果的验收条件", severity="blocking"))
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
        if path.startswith("BDEC:"):
            decision_id, _, field_name = path.split(":", 1)[1].partition(".")
            row = next((item for item in self.decisions
                        if item.get("id") == decision_id), None)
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
            if action == "remove":
                result.remove(target)
                history.append({
                    "kind": "assumption", "id": item_id, "text": target.get("text", ""),
                    "outcome": "removed", "reason": reason, "issue_id": issue_id,
                    "superseded_in_version": self.version + 1,
                })
                notes.append(f"assumption:{item_id}-")
            elif action == "update":
                changed = False
                old_text = target.get("text", "")
                if target.get("text") != row["text"]:
                    target["text"] = row["text"]
                    changed = True
                if target.get("verify_by") != row["verify_by"]:
                    target["verify_by"] = row["verify_by"]
                    changed = True
                if changed:
                    if old_text and old_text != target.get("text"):
                        history.append({
                            "kind": "assumption", "id": item_id, "text": old_text,
                            "outcome": "superseded", "reason": reason,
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
                for key in ("scope", "choice", "reason", "policy", "decision_key", "requirement_id"):
                    value = row.get(key, target.get(key, ""))
                    if target.get(key) != value:
                        target[key] = value
                        changed = True
                if changed:
                    if old_choice and old_choice != target.get("choice"):
                        history.append({
                            "kind": "decision", "id": item_id,
                            "text": f"{target.get('scope', '')}：{old_choice}",
                            "outcome": "superseded", "reason": reason,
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
        for row in revisions:
            try:
                issue = self.issue(row["issue_id"])
            except ContractError:
                continue
            if issue.get("status") not in {"open", "pending_verification"}:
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
            if not (changes or new_requirement or product_changes
                    or row.get("assumption_updates") or row.get("decision_updates")
                    or row.get("decision_table") or row.get("conditions")):
                rejected.append({
                    "issue_id": issue["id"], "reason": "接受异议但没有修改当前需求稿",
                    "code": "NO_CHANGE", "path": "changes", "field": "changes",
                    "allowed": list(REQUIREMENT_FIELDS) + list(PRODUCT_FIELDS),
                    "baseline_version": batch_version, "baseline_hash": batch_hash,
                })
                issue["last_rejection"] = "接受异议但没有修改当前需求稿，问题保持打开"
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
                                   for key, value in changes.items()}
                    updated = deepcopy(req_before)
                    for key, value in req_changes.items():
                        updated[key] = value
                    updated = normalize_requirement(updated, req_id=req_id, index=req_index)
                    req_after = updated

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
                    if ref.startswith("BDEC:"):
                        decision_ref, _, decision_field = ref.split(":", 1)[1].partition(".")
                        target_decision = next((row for row in decisions_after
                                                if row.get("id") == decision_ref), None)
                        return ((target_decision or {}).get(decision_field)
                                if decision_field else target_decision)
                    return self._read_target_path(ref)

                unchanged_reasons = {
                    str(item.get("ref")): str(item.get("reason") or "").strip()
                    for item in (row.get("unchanged_refs") or [])
                    if isinstance(item, dict) and item.get("ref")
                }
                checked_refs: dict[str, dict[str, Any]] = {}
                missing_unchanged: list[str] = []
                changed_any = False
                for ref in target_refs:
                    before_value = self._read_target_path(ref)
                    after_value = _after_value(ref)
                    if before_value is None and after_value is None:
                        continue
                    changed = before_value != after_value
                    if changed:
                        changed_any = True
                    else:
                        reason_text = unchanged_reasons.get(ref, "")
                        if ref in unchanged_reasons and not reason_text:
                            missing_unchanged.append(ref)
                        elif ref not in unchanged_reasons:
                            missing_unchanged.append(ref)
                    checked_refs[ref] = {
                        "before": deepcopy(before_value), "after": deepcopy(after_value),
                        "changed": changed,
                        "consistent_reason": unchanged_reasons.get(ref, ""),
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

                if "delivery_contract" in str(issue.get("text") or ""):
                    before_contract = (product_before or {}).get("delivery_contract") or {}
                    after_contract = (product_after or {}).get("delivery_contract") or {}
                    if not after_contract or after_contract == before_contract:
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
                record_before = req_batch_before if req_batch_before is not None else req_before
                record = self._new_revision(
                    issue, action="accept", requirement_id=req_id, reason=reason,
                    policy=policy, changed_fields=changed_fields,
                    before=record_before, after=req_after, version_before=old_version,
                    hash_before=old_hash,
                    extra={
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
                    })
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
                issue["status"] = "pending_verification"
                self.add_decision(scope=f"问题 {issue['id']}", choice="接受并修订当前需求稿",
                                  reason=reason, policy=policy, issue_id=issue["id"],
                                  requirement_id=req_id)
                applied.append(issue["id"])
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
                rejected.append(detail)
                issue["last_rejection"] = error.message
                issue["last_rejection_detail"] = detail
                continue
        if applied:
            self.version = batch_version + 1
            for record in batch_records:
                record["baseline_version"] = self.version
            self.refresh_decision_issues()
            self.refresh_internal_conditions()
            self.sync_constraint_candidates()
            self.sync_behavior_candidates()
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
            unchanged = (left is not None and right is not None
                         and left.get("hash") == row.get("left_hash")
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
            revision = next((row for row in self.revisions
                             if row["id"] == issue.get("revision_id")), None)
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
                if revision is not None:
                    revision["verified"] = {
                        "role": role_id, "note": check.get("note", ""),
                        "baseline_version": self.version, "baseline_hash": self.hash,
                        "at": now_iso(),
                    }
                resolved += 1
            else:
                issue["status"] = "open"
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
                issue.setdefault("failed_fixes", []).append({
                    **record,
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

    def missing_review_roles(self, roles: tuple[str, ...] = REQUIRED_REVIEW_ROLES) -> list[str]:
        current = {
            str(row.get("role")) for row in self.reviews
            if row.get("baseline_version") == self.version
            and row.get("baseline_hash") == self.hash}
        return [role for role in roles if role not in current]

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
                return "verify"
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

        missing_explicit = _explicit_missing(self.idea, self.constraints, self.requirements)
        check("explicit_coverage", "用户明确要求全部有对应落实",
              not missing_explicit,
              "未覆盖：" + "；".join(missing_explicit[:3]) if missing_explicit else "全部明确要求已映射")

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
            if not row.get("acceptance") or not all(is_valid_acceptance(x) for x in row["acceptance"]):
                acceptance_problems.append(f"{req_id} 验收条件不可判定")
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
                        current_roles = sorted({
                            row["role"] for row in self.reviews
                            if row.get("baseline_version") == self.version
                            and row.get("baseline_hash") == current_hash})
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

        current_hash = self.hash
        reviewed_roles = {
            row["role"] for row in self.reviews
            if row.get("baseline_version") == self.version
            and row.get("baseline_hash") == current_hash
        }
        missing_roles = [role for role in REQUIRED_REVIEW_ROLES if role not in reviewed_roles]
        check("role_reviews", "必需角色完成当前版本审查",
              not missing_roles,
              "未审查当前版本：" + "、".join(missing_roles) if missing_roles else "全部必需角色已审查")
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
            if key == "role_reviews":
                return "review_pending"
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
        stop_classes = {"external_blocked", "budget_exhausted", "internal_error"}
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
        for row in self.requirements:
            item = {
                "id": row["id"], "type": "requirement", "text": row["text"],
                "priority": row.get("priority") or "should",
                "acceptance": list(row.get("acceptance") or []),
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
        product["assumptions"] = deepcopy(self.assumptions)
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
            "assumptions": self.assumptions,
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
