"""Unified per-stage context construction and validation.

Every model-facing stage consumes the same frozen facts: request body text,
acceptance contract, selected design decisions, delivery contract and the
current module/task interface.  This module only resolves and validates that
data; it does not schedule tasks or run a second pipeline.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


class ContextError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _text(value: Any) -> str:
    return str(value or "").strip()


def requirement_catalog(spec: dict | None) -> dict[str, dict]:
    """Resolve requirement IDs to their frozen body text.

    New specs carry an explicit requirements list.  Legacy paired fixtures only
    carry decisions with requirement_ids; their scope/choice is the requirement
    body and remains valid input.  A bare ID with no text anywhere stays
    unresolved instead of being silently dropped.
    """
    spec = spec if isinstance(spec, dict) else {}
    catalog: dict[str, dict] = {}

    for row in spec.get("requirements") or []:
        if isinstance(row, dict):
            identifier = _text(row.get("id") or row.get("requirement_id"))
            text = _text(row.get("text") or row.get("user_goal") or row.get("name")
                         or row.get("statement"))
            if identifier and text:
                catalog.setdefault(identifier, {
                    "id": identifier,
                    "text": text,
                    "name": _text(row.get("name")) or text[:24],
                    "priority": _text(row.get("priority")),
                    "acceptance": [str(item) for item in row.get("acceptance") or []
                                   if str(item).strip()],
                })
        elif isinstance(row, str) and row.strip():
            # Positional legacy list: keep raw text under a synthetic key; only
            # usable when decisions reference it by index-like ID.
            catalog.setdefault(f"R-{len(catalog) + 1:02d}", {
                "id": f"R-{len(catalog) + 1:02d}", "text": row.strip(),
                "name": row.strip()[:24], "priority": "", "acceptance": [],
            })

    for decision in spec.get("decisions") or []:
        if not isinstance(decision, dict):
            continue
        text = _text(decision.get("scope") or decision.get("choice"))
        if not text:
            continue
        for ref in decision.get("requirement_ids") or []:
            identifier = _text(ref)
            if identifier and identifier not in catalog:
                catalog[identifier] = {
                    "id": identifier,
                    "text": text,
                    "name": text[:24],
                    "priority": "",
                    "acceptance": [],
                }
    return catalog


def resolve_requirements(spec: dict | None, refs: list[str] | None = None
                         ) -> tuple[list[dict], list[str]]:
    catalog = requirement_catalog(spec)
    wanted = [str(item) for item in (refs or []) if str(item).strip()]
    if not wanted:
        wanted = list(catalog)
    rows: list[dict] = []
    missing: list[str] = []
    for identifier in dict.fromkeys(wanted):
        row = catalog.get(identifier)
        if row is None:
            missing.append(identifier)
        else:
            rows.append(row)
    if missing and isinstance(spec, dict):
        # 历史标准规格只有编号，没有单独的需求正文区；仅对受信任的完整标准文件
        # 允许从模块职责/验收回退，新规格缺正文必须在调用模型前拒绝。
        try:
            import project_adapters
            trusted = project_adapters.is_trusted_legacy_standard(spec)
        except Exception:
            trusted = False
        if trusted:
            remaining = []
            for identifier in missing:
                text = ""
                for module in spec.get("modules") or []:
                    if (isinstance(module, dict)
                            and identifier in [str(x) for x in module.get("requirement_ids") or []]):
                        text = _text(module.get("responsibility") or module.get("name"))
                        if text:
                            break
                if not text:
                    for row in spec.get("acceptance") or []:
                        if (isinstance(row, dict)
                                and str(row.get("requirement_id") or "") == identifier):
                            text = _text(row.get("criterion"))
                            if text:
                                break
                if text:
                    rows.append({"id": identifier, "text": text, "name": text[:24],
                                 "priority": "", "acceptance": []})
                else:
                    remaining.append(identifier)
            missing = remaining
    return rows, missing


SUPPORTED_APP_TYPES = {"cli", "web"}
DELIVERY_MODES = {"multi_file", "single_file", "service"}
LAUNCH_MODES = {"command", "file", "http"}
CONTRACT_SOURCES = {"user_requirement", "reviewed_default", "legacy_standard"}
FIELD_SOURCES = {"user_requirement", "reviewed_default"}


def _strict_bool(raw: dict, key: str, label: str, *, required: bool = True) -> bool | None:
    if key not in raw:
        if required:
            raise ValueError(f"{label} 缺少布尔字段 {key}，不能根据关键词补全")
        return None
    value = raw[key]
    if not isinstance(value, bool):
        raise ValueError(f"{label}.{key} 必须是布尔值（true/false），实际 {type(value).__name__}")
    return value


def _strict_contract_source(raw: dict, label: str) -> tuple[str, list[dict], dict]:
    source = str(raw.get("source") or "").strip()
    if source not in CONTRACT_SOURCES:
        raise ValueError(f"{label}.source 非法：{raw.get('source')!r}")
    decisions_raw = raw.get("decisions")
    decisions: list[dict] = []
    if decisions_raw is not None:
        if not isinstance(decisions_raw, list):
            raise ValueError(f"{label}.decisions 必须是数组")
        for index, row in enumerate(decisions_raw):
            if not isinstance(row, dict):
                raise ValueError(f"{label}.decisions[{index}] 必须是对象")
            field = str(row.get("field") or "").strip()
            row_source = str(row.get("source") or "").strip()
            reason = str(row.get("reason") or "").strip()
            if not field or row_source not in FIELD_SOURCES:
                raise ValueError(f"{label}.decisions[{index}] 缺少 field 或合法 source")
            if row_source == "reviewed_default" and not reason:
                raise ValueError(f"{label}.decisions[{index}] 默认决定缺少审查依据")
            decisions.append({"field": field, "value": row.get("value"),
                              "source": row_source, "reason": reason})
    review = raw.get("review") if isinstance(raw.get("review"), dict) else {}
    if source == "reviewed_default":
        if raw.get("reviewed") is not True:
            raise ValueError(
                f"{label} 标记 reviewed_default 但未经过当前版本审查（reviewed!=true）")
        reviewed_by = review.get("reviewed_by")
        if not isinstance(reviewed_by, list) or not reviewed_by or not all(
                isinstance(item, str) and item.strip() for item in reviewed_by):
            raise ValueError(f"{label} 的 reviewed_default 缺少当前版本审查角色")
        if type(review.get("baseline_version")) is not int or review["baseline_version"] < 1:
            raise ValueError(f"{label} 的 reviewed_default 缺少当前基线版本")
        if not str(review.get("baseline_hash") or "").strip():
            raise ValueError(f"{label} 的 reviewed_default 缺少当前基线哈希")
        if not any(row["source"] == "reviewed_default" for row in decisions):
            raise ValueError(f"{label} 的 reviewed_default 没有逐项默认决定来源")
        required_fields = {"app_type", "delivery", "entry", "offline",
                           "allows_backend", "allows_network"}
        missing = required_fields - {row["field"] for row in decisions}
        if missing:
            raise ValueError(f"{label} 的默认交付决定未逐项记录：" + "、".join(sorted(missing)))
    return source, decisions, review


def _unsupported_contract(app_type: str, label: str, source: str = "user_requirement") -> dict:
    return {
        "app_type": app_type,
        "capability": "unsupported",
        "supported": False,
        "unsupported_reason": f"{label} 声明的项目类型 {app_type!r} 暂不支持；不会改写为 CLI",
        "interaction": app_type,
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
        "decisions": [],
        "reviewed": False,
        "review_status": "not_applicable",
        "review": {},
    }


def _legacy_contract(spec: dict, profile: dict | None) -> dict:
    declared = _text(spec.get("app_type")).lower() or _text((profile or {}).get("app_type")).lower()
    if declared in {"static_web", "static"}:
        app_type = "web"
        static = True
    elif declared in {"web", "service_web", "web_service"}:
        app_type = "web"
        static = False
    elif declared in {"cli", ""}:
        app_type = "cli"
        static = False
    else:
        return _unsupported_contract(declared, "legacy spec", source="legacy_standard")
    return {
        "app_type": app_type,
        "capability": "cli" if app_type == "cli" else ("static_web" if static else "web_service"),
        "supported": True,
        "interaction": app_type,
        "delivery": "multi_file" if app_type == "cli" else ("single_file" if static else "service"),
        "entry": "index.html" if static else "main.py",
        "start": "",
        "launch": "command" if app_type == "cli" else ("file" if static else "http"),
        "offline": True if app_type == "cli" or static else False,
        "allows_backend": app_type == "web" and not static,
        "allows_network": False if app_type == "cli" or static else True,
        "allows_external_dependencies": False,
        "required_artifacts": ["index.html" if static else "main.py"],
        "user_io": {},
        "error_semantics": "",
        "references": {},
        "source": "legacy_standard",
        "decisions": [],
        "reviewed": False,
        "review_status": "legacy_compat",
        "review": {},
    }


def _normalize_contract(raw: Any, spec: dict, profile: dict | None) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("缺少冻结的交付契约；请返回需求协调者定向补全并完成审查")
    label = "delivery_contract"
    declared = str(raw.get("app_type") or "").strip()
    if not declared:
        raise ValueError(f"{label} 缺少 app_type，冻结后不能重新猜测")
    app_lower = declared.lower()
    if app_lower not in SUPPORTED_APP_TYPES:
        return _unsupported_contract(declared, label)
    required = ("app_type", "interaction", "delivery", "launch", "entry",
                "allows_backend", "offline", "allows_network",
                "allows_external_dependencies", "required_artifacts")
    missing = [key for key in required if key not in raw or raw.get(key) is None]
    if missing:
        raise ValueError(
            f"{label} 缺少明确字段：" + "、".join(missing)
            + "；请返回需求协调者补全并完成审查，不能由画像/适配器补决定")
    app_type = app_lower
    interaction = str(raw.get("interaction") or "").strip().lower()
    if interaction not in SUPPORTED_APP_TYPES:
        raise ValueError(f"{label}.interaction 非法：{raw.get('interaction')!r}")
    if interaction != app_type:
        raise ValueError(f"{label}: app_type={app_type} 与 interaction={interaction} 冲突")
    delivery = str(raw.get("delivery") or "").strip().lower()
    if delivery not in DELIVERY_MODES:
        raise ValueError(f"{label}.delivery 非法：{raw.get('delivery')!r}（只接受 {'/'.join(sorted(DELIVERY_MODES))}）")
    offline = _strict_bool(raw, "offline", label)
    allows_backend = _strict_bool(raw, "allows_backend", label)
    allows_network = _strict_bool(raw, "allows_network", label)
    allows_external = _strict_bool(raw, "allows_external_dependencies", label)
    entry = str(raw.get("entry") or "").strip()
    if not entry:
        raise ValueError(f"{label} 缺少入口 entry，冻结后不能重新猜测")
    launch = str(raw.get("launch") or "").strip().lower()
    if launch not in LAUNCH_MODES:
        raise ValueError(f"{label}.launch 非法：{raw.get('launch')!r}")
    source, decisions, review = _strict_contract_source(raw, label)
    if source == "legacy_standard":
        try:
            import project_adapters
            trusted = project_adapters.is_trusted_legacy_standard(spec)
        except Exception:
            trusted = False
        if not trusted:
            raise ValueError("legacy_standard 交付契约只对可信标准规格内容开放")
    if delivery == "single_file" and allows_backend:
        raise ValueError("单文件交付契约不允许同时要求后端服务")
    if delivery == "service" and not allows_backend:
        raise ValueError("service 交付契约必须允许后端服务")
    if offline and allows_network:
        raise ValueError("离线交付契约不能允许网络访问")
    if launch == "file" and allows_backend:
        raise ValueError("file:// 启动契约不能同时依赖后端服务")
    if app_type == "cli" and delivery == "service":
        raise ValueError("命令行交付不能声明 service 交付方式")
    required_artifacts = raw.get("required_artifacts")
    if required_artifacts is None:
        required_artifacts = []
    if not isinstance(required_artifacts, list) or not all(
            isinstance(item, str) and item.strip() for item in required_artifacts):
        raise ValueError(f"{label}.required_artifacts 必须是字符串数组")
    if delivery == "single_file" and len(required_artifacts) > 1:
        raise ValueError("单文件交付契约只能声明一个必需产物")
    capability_name = ("cli" if app_type == "cli" else
                       "static_web" if not allows_backend else "web_service")
    contract = {
        "app_type": app_type,
        "capability": capability_name,
        "supported": True,
        "interaction": interaction,
        "delivery": delivery,
        "entry": entry,
        "start": str(raw.get("start") or "").strip(),
        "launch": launch or ("command" if app_type == "cli" else
                             "file" if capability_name == "static_web" else "http"),
        "offline": offline,
        "allows_backend": allows_backend,
        "allows_network": allows_network,
        "allows_external_dependencies": allows_external,
        "required_artifacts": [str(item).strip() for item in required_artifacts],
        "user_io": raw.get("user_io") if isinstance(raw.get("user_io"), dict) else {},
        "error_semantics": str(raw.get("error_semantics") or "").strip(),
        "references": raw.get("references") if isinstance(raw.get("references"), dict) else {},
        "source": source,
        "decisions": decisions,
        "reviewed": bool(raw.get("reviewed")) if source == "reviewed_default" else False,
        "review_status": str(raw.get("review_status") or (
            "reviewed" if source == "reviewed_default" else "not_required")),
        "review": review,
    }
    if raw.get("name"):
        contract["name"] = _text(raw.get("name"))
    return contract


def delivery_contract(spec: dict | None, profile: dict | None = None) -> dict:
    """Resolve and strictly validate the frozen delivery contract.

    Pre-freeze understanding belongs in the baseline; after freeze this reader
    never infers from keywords or coerces strings.  Missing new-run contracts
    raise so the caller returns to the requirement coordinator.
    """
    spec = spec if isinstance(spec, dict) else {}
    profile = profile if isinstance(profile, dict) else {}
    spec_type = _text(spec.get("app_type")).lower()
    profile_type = _text(profile.get("app_type")).lower()
    spec_family = {"static_web": "web", "static": "web", "service_web": "web",
                   "web_service": "web"}.get(spec_type, spec_type)
    profile_family = {"static_web": "web", "static": "web", "service_web": "web",
                      "web_service": "web"}.get(profile_type, profile_type)
    if spec_type and spec_type not in {"cli", "web", "static_web", "static",
                                       "service_web", "web_service"}:
        return _unsupported_contract(_text(spec.get("app_type")), "规格 app_type")
    if profile_type and profile_type not in {"cli", "web", "static_web", "static",
                                             "service_web", "web_service"}:
        return _unsupported_contract(_text(profile.get("app_type")), "产品画像 app_type")
    if spec_family and profile_family and spec_family != profile_family:
        raise ValueError(f"规格项目类型 {spec_type} 与产品画像 {profile_type} 不一致")
    candidates = []
    for label, candidate in (
            ("spec", spec.get("delivery_contract")),
            ("spec.product", (spec.get("product") or {}).get("delivery_contract")
             if isinstance(spec.get("product"), dict) else None)):
        if candidate is not None:
            if not isinstance(candidate, dict):
                raise ValueError(f"{label} 交付契约必须是对象")
            candidates.append((label, candidate))
    if not candidates:
        try:
            import project_adapters
            trusted = project_adapters.is_trusted_legacy_standard(spec)
            if not trusted:
                # Legacy standard copies loaded from cases/specs may carry an
                # older body edit with the original stored hash; keep that
                # migration path only for known standard spec ids/hashes.
                import json as _json
                from pathlib import Path as _Path
                root = _Path(__file__).resolve().parents[3]
                spec_id = str(spec.get("spec_id") or "")
                stored = str(spec.get("hash") or "")
                if spec_id and stored:
                    for path in (root / "cases" / "specs").glob("*.spec.json"):
                        try:
                            data = _json.loads(path.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        if (str(data.get("spec_id") or "") == spec_id
                                and str(data.get("hash") or "") == stored):
                            trusted = True
                            break
        except Exception:
            trusted = False
        if trusted:
            contract = _legacy_contract(spec, profile)
            for declared, family in ((spec_type, spec_family), (profile_type, profile_family)):
                if declared and family != ("web" if contract["app_type"] == "web" else contract["app_type"]):
                    raise ValueError(f"交付契约与声明项目类型冲突：{declared} vs {contract['app_type']}")
            return contract
        raise ValueError("缺少冻结的交付契约；请返回需求协调者定向补全并完成审查后再进入画像/编码")
    contract = _normalize_contract(candidates[0][1], spec, profile)
    if contract.get("supported") is False:
        return contract
    profile_contract = profile.get("delivery_contract") if isinstance(profile, dict) else None
    if isinstance(profile_contract, dict):
        for key in ("app_type", "delivery", "entry", "launch", "offline",
                    "allows_backend", "allows_network"):
            if key not in profile_contract:
                continue
            value = profile_contract[key]
            if key in {"app_type", "delivery", "entry", "launch"}:
                if not isinstance(value, str):
                    continue
                normalized = value.strip().lower()
            else:
                if not isinstance(value, bool):
                    continue
                normalized = value
            if normalized != contract.get(key):
                raise ValueError(
                    f"规格与产品画像交付契约冲突（{key}）："
                    f"规格={contract.get(key)!r}，画像={normalized!r}")
    # A second contract (spec vs profile) must not silently override the first.
    if len(candidates) > 1:
        spec_first = candidates[0][0] in {"spec", "spec.product"}
        for label, other in candidates[1:]:
            if label == "profile" and spec_first:
                # 画像只是模型输出，不能决定交付契约；只核对它显式写出的基础字段
                # 是否与冻结契约冲突，不要求画像复刻审查元数据（会被冻结契约覆盖）。
                if isinstance(other, dict):
                    for key in ("app_type", "delivery", "entry", "launch", "offline",
                                "allows_backend", "allows_network"):
                        if key not in other:
                            continue
                        value = other[key]
                        if key in {"app_type", "delivery", "entry", "launch"}:
                            if not isinstance(value, str):
                                continue
                            normalized = value.strip().lower()
                        else:
                            if not isinstance(value, bool):
                                continue
                            normalized = value
                        if normalized != contract.get(key):
                            raise ValueError(
                                f"规格与产品画像交付契约冲突（{key}）："
                                f"规格={contract.get(key)!r}，画像={normalized!r}")
                continue
            other_norm = _normalize_contract(other, spec, profile)
            if other_norm.get("supported") is False:
                return other_norm
            for key in ("app_type", "delivery", "entry", "launch", "offline",
                        "allows_backend", "allows_network"):
                if key in other and other_norm.get(key) != contract.get(key):
                    raise ValueError(
                        f"规格与{label}交付契约冲突（{key}）：规格={contract.get(key)!r}，"
                        f"画像={other_norm.get(key)!r}")
    contract_type = "web" if contract["app_type"] == "web" else "cli"
    for declared, family, label in ((spec_type, spec_family, "规格"),
                                    (profile_type, profile_family, "产品画像")):
        if declared and family != contract_type:
            raise ValueError(
                f"交付契约与{label}项目类型冲突：{label}={declared}，契约={contract['app_type']}")
    return contract


def has_declared_delivery(spec: dict | None) -> bool:
    spec = spec if isinstance(spec, dict) else {}
    return (isinstance(spec.get("product"), dict)
            or isinstance(spec.get("delivery_contract"), dict)
            or bool(_text(spec.get("app_type"))))


def validate_spec_delivery(spec: dict | None) -> dict | None:
    """Reject missing/unsupported delivery contract before planning or import.

    Bare legacy fixtures without any delivery declaration keep their existing
    compatibility path; specs produced by the baseline pipeline always carry a
    declaration and are checked strictly.
    """
    spec = spec if isinstance(spec, dict) else {}
    if not has_declared_delivery(spec):
        return None
    contract = delivery_contract(spec)
    if contract.get("supported") is False:
        raise ContextError(
            "UNSUPPORTED_DELIVERY_TYPE",
            f"不支持的项目类型 {contract.get('app_type')}：{contract.get('unsupported_reason', '')}")
    return contract


def capability(spec: dict | None, profile: dict | None = None) -> str:
    contract = delivery_contract(spec, profile)
    return str(contract.get("capability") or (
        "static_web" if contract["app_type"] == "static_web" else
        "web_service" if contract["app_type"] == "web" else "cli"))


def _relevant_refs(task: dict | None, module: dict | None) -> list[str]:
    refs: list[str] = []
    for source in (task or {}, module or {}):
        for key in ("requirement_refs", "requirement_ids"):
            for item in source.get(key) or []:
                value = _text(item)
                if value and value not in refs:
                    refs.append(value)
    return refs


def _relevant_decisions(spec: dict, refs: list[str], module: dict) -> list[dict]:
    module_decisions = {str(item) for item in module.get("decision_ids") or []}
    rows = []
    for row in spec.get("decisions") or []:
        if not isinstance(row, dict):
            continue
        row_refs = {str(item) for item in row.get("requirement_ids") or []}
        if str(row.get("id") or "") in module_decisions or row_refs & set(refs):
            rows.append(row)
    return rows


def _relevant_acceptance(spec: dict, refs: list[str], module: dict) -> list[dict]:
    module_id = str(module.get("module_id") or "")
    spec_module_id = module_id[4:] if module_id.startswith("MOD-") else ""
    rows = []
    for row in spec.get("acceptance") or []:
        if not isinstance(row, dict):
            continue
        mapped = {str(item) for item in row.get("module_ids") or []}
        if (spec_module_id and spec_module_id in mapped) or (
                row.get("requirement_id") and str(row["requirement_id"]) in refs):
            rows.append(row)
    return rows


def build_task_context(spec: dict | None, task: dict | None, module: dict | None,
                       scaffold: dict | None, *, profile: dict | None = None,
                       workspace: str | Path | None = None) -> dict:
    spec = spec if isinstance(spec, dict) else {}
    task = task if isinstance(task, dict) else {}
    module = module if isinstance(module, dict) else {}
    scaffold = scaffold if isinstance(scaffold, dict) else {}
    refs = _relevant_refs(task, module)
    requirements, missing = resolve_requirements(spec, refs)
    try:
        contract = delivery_contract(spec, profile)
    except ValueError:
        if spec:
            raise
        contract = _legacy_contract({}, profile)
    dependencies = []
    allowed = {str(item) for item in module.get("allowed_imports") or []}
    for sibling in scaffold.get("modules") or []:
        if str(sibling.get("module_id") or "") not in allowed:
            continue
        dependencies.append({
            "module_id": sibling.get("module_id"),
            "file_path": sibling.get("file_path"),
            "import_path": sibling.get("import_path"),
            "responsibility": sibling.get("responsibility"),
            "exports": sibling.get("exports") or [],
            "acceptance_ids": sibling.get("acceptance_ids") or [],
        })
    frozen_tests: list[dict] = []
    if workspace and module.get("test_file"):
        test_path = Path(workspace) / str(module["test_file"])
        if test_path.is_file():
            frozen_tests.append({
                "path": str(module["test_file"]),
                "sha256": hashlib.sha256(test_path.read_bytes()).hexdigest(),
            })
    web_contract = None
    if isinstance(profile, dict) and isinstance(profile.get("web"), dict):
        web_contract = profile["web"]
    elif isinstance(module.get("web_contract"), dict):
        web_contract = module["web_contract"]
    context = {
        "task": {
            "task_id": task.get("task_id"),
            "name": task.get("name"),
            "deliverable": task.get("deliverable"),
            "acceptance_items": [str(item) for item in task.get("acceptance_items") or []],
            "write_paths": [str(item) for item in task.get("write_paths") or []]
            or [str(module.get("file_path") or "")],
            "requirement_refs": refs,
            "design_refs": [str(item) for item in task.get("design_refs") or []],
            "confirmed_change": task.get("change_context"),
        },
        "module": module,
        "requirements": requirements,
        "missing_requirements": missing,
        "constraints": [str(item) for item in (spec.get("constraints") or [])
                        if str(item).strip()],
        "architecture": str(spec.get("architecture") or ""),
        "non_goals": [row for row in (spec.get("non_goals") or [])
                      if isinstance(row, (dict, str))],
        "not_adopted": [row for row in (spec.get("not_adopted") or [])
                        if isinstance(row, (dict, str))],
        "design_decisions": _relevant_decisions(spec, refs, module),
        "acceptance": _relevant_acceptance(spec, refs, module),
        "delivery_contract": contract,
        "app_type": contract["app_type"],
        "profile_summary": {
            "app_name": (profile or {}).get("app_name"),
            "app_type": (profile or {}).get("app_type"),
            "summary": (profile or {}).get("summary"),
        } if isinstance(profile, dict) else {},
        "web_contract": web_contract,
        "approved_cases": module.get("approved_cases") or [],
        "dependencies": dependencies,
        "frozen_tests": frozen_tests,
    }
    return context


def validate_task_context(context: dict, *, require_requirement_text: bool = True) -> None:
    missing = list(context.get("missing_requirements") or [])
    if require_requirement_text and missing:
        raise ContextError(
            "MISSING_REQUIREMENT_CONTEXT",
            "以下需求只有编号、找不到正文，拒绝调用模型：" + "、".join(missing))
    if require_requirement_text and not context.get("requirements"):
        raise ContextError(
            "MISSING_REQUIREMENT_CONTEXT",
            "任务上下文没有任何需求正文来源，拒绝仅凭任务名调用模型")
    module = context.get("module") if isinstance(context.get("module"), dict) else {}
    acceptance_rows = context.get("acceptance") or []
    present_acceptance = {str(row.get("id") or "") for row in acceptance_rows
                          if isinstance(row, dict)}
    expected_acceptance = {str(item) for item in module.get("acceptance_ids") or []
                           if str(item).strip()}
    missing_acceptance = sorted(expected_acceptance - present_acceptance)
    if missing_acceptance:
        raise ContextError(
            "MISSING_ACCEPTANCE_CONTEXT",
            "模块引用的冻结验收找不到正文：" + "、".join(missing_acceptance))
    decisions = context.get("design_decisions") or []
    present_decisions = {str(row.get("id") or "") for row in decisions
                         if isinstance(row, dict)}
    expected_decisions = {str(item) for item in module.get("decision_ids") or []
                          if str(item).strip()}
    missing_decisions = sorted(expected_decisions - present_decisions)
    if missing_decisions:
        raise ContextError(
            "MISSING_DESIGN_CONTEXT",
            "模块引用的设计决定找不到正文：" + "、".join(missing_decisions))
    write_paths = ((context.get("task") or {}).get("write_paths")
                   if isinstance(context.get("task"), dict) else [])
    if not [str(item) for item in write_paths or [] if str(item).strip()]:
        raise ContextError("MISSING_WRITE_SCOPE", "任务缺少允许写入路径，拒绝调用模型")
    contract = context.get("delivery_contract")
    if not isinstance(contract, dict) or not contract.get("app_type"):
        raise ContextError("MISSING_DELIVERY_CONTRACT", "缺少冻结的交付契约")
    if contract.get("supported") is False or contract.get("capability") == "unsupported":
        raise ContextError(
            "UNSUPPORTED_DELIVERY_TYPE",
            f"不支持的项目类型 {contract.get('app_type')}：{contract.get('unsupported_reason', '')}")
    if not contract.get("entry"):
        raise ContextError("MISSING_DELIVERY_CONTRACT", "交付契约缺少入口定义")
