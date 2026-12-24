"""讨论收敛后的功能归纳：把观点与方案范围收成可落模块的清单。

功能依据与辅助证据分开：每条新功能必须引用冻结需求 R 编号（requirement_refs，
兼容旧字段 source_refs）；主张、方案、约束、行为决策（BDEC）等只能作为辅助证据
写入 evidence_refs，不能代替需求覆盖。程序生成同一份引用目录，同时提供给模型
提示、校验器和规格映射，避免三处各说各话。
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from .constraints import shares_topic
from .contracts import ContractError
from .roles import Role
from .snapshot import Snapshot, _human_resolutions
from .storage import content_hash, now_iso, read_json, write_json

FEATURE_ROLE = Role(
    id="feature",
    name="功能归纳",
    focus="把讨论结论收敛为职责内聚、可独立交付的功能与模块边界",
    must_answer=(
        "哪些能力是首版必须有的？",
        "哪些功能共享同一模块职责、接口或数据归属？",
        "每条功能能追到哪条冻结需求和哪些辅助证据？",
    ),
    forbidden="不要把问题定义、关键路径、结构边界写成功能名；不要按按钮、页面动作或测试分类拆分模块。",
)

# 这些词描述的是讨论过程或方案边界，不是用户能用的功能。
PROCESS_WORDS = ("问题定义", "关键路径", "全部范围", "结构边界", "剩余预算")
PRIORITIES = ("high", "medium", "low")
MIN_FEATURES = 1
# 只保留契约 schema 的硬上限；生产规格不会按需求条数裁剪真实功能。
MAX_FEATURES = 200
FEATURES_STATE_FILENAME = "features_state.json"
MAX_FEATURE_SOURCE_REPAIRS = 2

# 引用类型 → (中文类型名, 允许出现的字段)。
# source_refs 只保留给旧数据兼容，新协议统一使用 requirement_refs / evidence_refs。
REFERENCE_TYPE_META: dict[str, tuple[str, tuple[str, ...]]] = {
    "requirement": ("冻结需求", ("requirement_refs",)),
    "constraint": ("约束", ("evidence_refs",)),
    "claim": ("讨论主张", ("evidence_refs",)),
    "option": ("候选方案", ("evidence_refs",)),
    "behavior_decision": ("行为决策", ("evidence_refs",)),
    "open_question": ("待澄清问题", ()),
}
FEATURE_SOURCE_FIELDS = ("requirement_refs", "evidence_refs", "source_refs")
REPAIRABLE_FEATURE_CODES = {
    "FEATURE_REFS", "FEATURE_REF_TYPE", "FEATURE_REQUIREMENT_MISSING",
}


def _clip(text: Any, limit: int = 180) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit] + "…"


def claim_requirements(snapshot: Snapshot, board: Any) -> dict[str, list[str]]:
    """把讨论主张/方案范围映射到快照需求编号。

    模型给的主张通常不带 requirement_ids；这里先用显式引用，再用正文重叠
    （双向重叠，防止长句包短句时漏掉）反查，最后把方案范围按“范围：…”条目
    对应回需求。映射结果同时用于 features 上下文和规格生成。
    """
    known = {item["id"] for item in snapshot.requirements}
    mapping: dict[str, list[str]] = {}

    def match(text: str) -> list[str]:
        hits: list[str] = []
        for item in snapshot.requirements:
            requirement_text = str(item.get("text") or "")
            if not requirement_text:
                continue
            if (shares_topic(text, requirement_text)
                    or shares_topic(requirement_text, text)):
                hits.append(item["id"])
        return list(dict.fromkeys(hits))[:5]

    for row in getattr(board, "claims", []):
        explicit = [str(item) for item in (row.get("requirement_ids") or [])
                    if str(item) in known]
        mapping[row["id"]] = (list(dict.fromkeys(explicit))
                              if explicit else match(str(row.get("text") or "")))

    for row in getattr(board, "options", []):
        scopes = [str(item) for item in (row.get("scope") or []) if str(item)]
        hits: list[str] = []
        for scope in scopes:
            hits.extend(item["id"] for item in snapshot.requirements
                        if str(item.get("text") or "") == f"范围：{scope}")
        if not hits:
            hits = match(" ".join(scopes))
        mapping[row["id"]] = list(dict.fromkeys(hits))[:5]
    return mapping


def _decision_rows(context: dict[str, Any]) -> list[dict[str, Any]]:
    sources: list[Any] = []
    sources.extend(context.get("behavior_decisions") or [])
    sources.extend(context.get("decisions") or [])
    snapshot = context.get("snapshot")
    if isinstance(snapshot, dict):
        product = snapshot.get("product")
        if isinstance(product, dict):
            sources.extend(product.get("decisions") or [])
    baseline = context.get("baseline")
    if isinstance(baseline, dict):
        sources.extend(baseline.get("decisions") or [])
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in sources:
        if isinstance(row, str):
            identifier, scope, choice, reason = row.strip(), "", "", ""
        elif isinstance(row, dict):
            identifier = str(row.get("id") or "").strip()
            scope = str(row.get("scope") or "").strip()
            choice = str(row.get("choice") or "").strip()
            reason = str(row.get("reason") or "").strip()
        else:
            continue
        if not identifier or identifier in seen:
            continue
        seen.add(identifier)
        rows.append({"id": identifier, "scope": scope, "choice": choice,
                     "reason": reason})
    return rows


def build_context(idea: str, snapshot: Snapshot, board: Any) -> dict[str, Any]:
    refs = claim_requirements(snapshot, board)
    snapshot_json = snapshot.to_json()
    behavior_decisions = _decision_rows({
        "snapshot": snapshot_json,
        "baseline": getattr(board, "baseline", None) if board is not None else None,
    })
    context: dict[str, Any] = {
        "idea": idea,
        "snapshot": snapshot_json,
        "claims": [{"id": row["id"], "text": row.get("text", ""),
                    "role": row.get("role", ""),
                    "requirement_ids": refs.get(row["id"], [])}
                   for row in getattr(board, "claims", [])],
        "options": [{"id": row["id"], "name": row.get("name", ""),
                     "scope": list(row.get("scope") or []),
                     "requirement_ids": refs.get(row["id"], [])}
                    for row in getattr(board, "options", [])],
        "behavior_decisions": behavior_decisions,
        # 人工裁决优先于候选方案，功能归纳必须能看到。
        "human_resolutions": _human_resolutions(board),
    }
    context["reference_catalog"] = build_reference_catalog(context)
    return context


def build_reference_catalog(context: dict[str, Any]) -> list[dict[str, Any]]:
    """程序生成的统一引用目录：编号、类型、内容、允许出现的字段。"""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(identifier: Any, kind: str, content: Any) -> None:
        ref = str(identifier or "").strip()
        if not ref or ref in seen or kind not in REFERENCE_TYPE_META:
            return
        seen.add(ref)
        label, fields = REFERENCE_TYPE_META[kind]
        rows.append({
            "id": ref,
            "type": kind,
            "label": label,
            "content": _clip(content),
            "allowed_fields": list(fields),
        })

    snapshot = context.get("snapshot")
    if isinstance(snapshot, dict):
        for item in snapshot.get("items") or []:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "")
            if kind == "requirement":
                add(item.get("id"), "requirement", item.get("text"))
            elif kind == "constraint":
                add(item.get("id"), "constraint", item.get("text"))
            elif kind == "open":
                add(item.get("id"), "open_question", item.get("text"))
    for row in context.get("claims") or []:
        if not isinstance(row, dict):
            continue
        detail = str(row.get("text") or "")
        requirement_ids = row.get("requirement_ids") or []
        if requirement_ids:
            detail += f"（关联需求：{'、'.join(str(x) for x in requirement_ids)}）"
        add(row.get("id"), "claim", detail)
    for row in context.get("options") or []:
        if not isinstance(row, dict):
            continue
        scope = row.get("scope") or []
        detail = " · ".join([str(row.get("name") or "")]
                            + [str(x) for x in (scope if isinstance(scope, list) else [scope])])
        add(row.get("id"), "option", detail)
    for row in _decision_rows(context):
        detail = " · ".join(part for part in (row.get("scope"), row.get("choice"),
                                              row.get("reason")) if part)
        add(row.get("id"), "behavior_decision", detail or row.get("id"))
    return rows


def _catalog_for(context: dict[str, Any]) -> list[dict[str, Any]]:
    stored = context.get("reference_catalog")
    if isinstance(stored, list) and stored:
        return [row for row in stored if isinstance(row, dict) and row.get("id")]
    return build_reference_catalog(context)


def _catalog_index(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(row["id"]): row for row in _catalog_for(context) if row.get("id")}


def feature_reference_prompt(context: dict[str, Any]) -> str:
    """模型提示复用同一份引用目录，明确每个编号类型与允许字段。"""
    catalog = _catalog_for(context)
    requirements = [row for row in catalog if row.get("type") == "requirement"]
    auxiliary = [row for row in catalog if row.get("type") != "requirement"]
    lines = [
        "\n功能清单引用目录（程序生成，与校验器/规格映射共用同一份目录）：",
        "requirement_refs 只能填写下列冻结需求；每条功能至少一个：",
    ]
    if requirements:
        lines.extend(f"- {row['id']} [{row['label']}] {row['content']}"
                     for row in requirements)
    else:
        lines.append("- （无冻结需求）")
    lines.append("evidence_refs 只能填写下列辅助证据，可留空，不能代替需求覆盖：")
    if auxiliary:
        lines.extend(
            f"- {row['id']} [{row['label']}] 允许字段={'/'.join(row.get('allowed_fields') or []) or '不可作为来源'}：{row['content']}"
            for row in auxiliary
        )
    else:
        lines.append("- （无辅助证据）")
    lines.append("不得把 BDEC、CLM、OPT、约束或待澄清问题填入 requirement_refs；"
                 "编号类型不适用时必须改填 evidence_refs 并补上真实冻结需求，不得编造编号。")
    return "\n".join(lines) + "\n"


def _allowed_ids(context: dict[str, Any]) -> set[str]:
    """旧版兼容：仅用于未启用引用目录的旧调用/旧测试上下文。"""
    allowed = {item["id"] for item in context.get("snapshot", {}).get("items", [])
               if item.get("id")}
    allowed |= {row["id"] for row in context.get("claims", []) if row.get("id")}
    allowed |= {row["id"] for row in context.get("options", []) if row.get("id")}
    return allowed


def _strict_protocol(context: dict[str, Any], rows: list[Any]) -> bool:
    """新字段或包含行为决策（BDEC）的目录启用严格区分协议；纯旧源兼容旧行为。"""
    if any(isinstance(row, dict) and any(field in row for field in
                                         ("requirement_refs", "evidence_refs"))
           for row in rows):
        return True
    if context.get("behavior_decisions") or context.get("decisions"):
        return True
    catalog = _catalog_for(context)
    return isinstance(catalog, list) and any(
        isinstance(row, dict) and row.get("type") == "behavior_decision"
        for row in catalog)


def _inferred(value: Any, index: int) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    raise ContractError("FEATURE_INFERRED", "inferred 必须明确标成布尔值",
                        f"features[{index}].inferred")


def _feature_module_boundary(row: dict[str, Any]) -> tuple[str, str]:
    key = ""
    name = ""
    for field in ("module_key", "module_id", "group_key", "component_key"):
        value = str(row.get(field) or "").strip()
        if value:
            key = value
            break
    for field in ("module", "group", "component"):
        raw = row.get(field)
        if isinstance(raw, dict):
            key = key or str(raw.get("key") or raw.get("id") or raw.get("name") or "").strip()
            name = name or str(raw.get("name") or raw.get("title") or "").strip()
        elif isinstance(raw, str) and raw.strip():
            key = key or raw.strip()
            name = name or raw.strip()
    name = name or str(row.get("module_name") or "").strip()
    if not key and name:
        key = name
    return key, name


_SHARED_RESOURCE_FIELDS = (
    "name", "kind", "role", "owner_module", "maintainer", "contract",
    "contract_version", "contract_hash", "access_interface", "interfaces",
)


def _feature_shared_resources(row: dict[str, Any], index: int) -> list[dict[str, Any]]:
    raw = row.get("shared_resources")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ContractError("FEATURE_SHARED_RESOURCE",
                            "shared_resources 必须是列表",
                            f"features[{index}].shared_resources")
    declarations: list[dict[str, Any]] = []
    for position, item in enumerate(raw):
        field = f"features[{index}].shared_resources[{position}]"
        if isinstance(item, str):
            item = {"id": item}
        if not isinstance(item, dict):
            raise ContractError("FEATURE_SHARED_RESOURCE", "共享资源声明必须是对象", field)
        resource_id = str(item.get("id") or item.get("resource_id")
                          or item.get("name") or "").strip()
        if not resource_id:
            raise ContractError("FEATURE_SHARED_RESOURCE", "共享资源声明缺少 id", field)
        declaration: dict[str, Any] = {"id": resource_id}
        for key in _SHARED_RESOURCE_FIELDS:
            if key in item and item.get(key) not in (None, ""):
                declaration[key] = item[key]
        declarations.append(declaration)
    return declarations


def _ref_list(value: Any, field: str, index: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value):
        raise ContractError("FEATURE_REFS", f"{field} 必须是编号数组",
                            f"features[{index}].{field}")
    return list(dict.fromkeys(str(item).strip() for item in value))


def _catalog_ref(ref: str, field: str, index: int,
                 index_map: dict[str, dict[str, Any]],
                 *, allow_requirement_alias: bool = False) -> dict[str, Any]:
    row = index_map.get(ref)
    if row is None:
        raise ContractError("FEATURE_REFS", f"来源不存在：{ref}",
                            f"features[{index}].{field}", value=ref)
    allowed = list(row.get("allowed_fields") or [])
    if field not in allowed:
        if allow_requirement_alias and row.get("type") == "requirement":
            return row
        labels = "、".join(allowed) or "不允许作为来源字段"
        raise ContractError(
            "FEATURE_REF_TYPE",
            f"引用类型不适用：{ref} 的类型是{row.get('label') or row.get('type')}，"
            f"只能填写到 {labels}，不能填写到 {field}",
            f"features[{index}].{field}", expected=allowed, value=ref)
    return row


def _normalize_feature_sources(row: dict[str, Any], index: int,
                               context: dict[str, Any]) -> tuple[list[str], list[str]]:
    index_map = _catalog_index(context)
    requirement_refs: list[str] = []
    evidence_refs: list[str] = []
    if "requirement_refs" in row:
        raw = _ref_list(row.get("requirement_refs"), "requirement_refs", index)
        for ref in raw:
            _catalog_ref(ref, "requirement_refs", index, index_map)
            requirement_refs.append(ref)
    if "evidence_refs" in row:
        raw = _ref_list(row.get("evidence_refs"), "evidence_refs", index)
        for ref in raw:
            _catalog_ref(ref, "evidence_refs", index, index_map)
            evidence_refs.append(ref)
    # 兼容旧字段 source_refs：只允许冻结需求；BDEC/主张等必须放 evidence_refs。
    if "source_refs" in row:
        raw = _ref_list(row.get("source_refs"), "source_refs", index)
        for ref in raw:
            _catalog_ref(ref, "source_refs", index, index_map,
                         allow_requirement_alias=True)
            if ref not in requirement_refs:
                requirement_refs.append(ref)
    if not requirement_refs:
        raise ContractError(
            "FEATURE_REQUIREMENT_MISSING",
            "每条功能必须关联至少一个冻结需求 R 编号（requirement_refs）；"
            "BDEC、主张等辅助证据不能代替需求覆盖",
            f"features[{index}].requirement_refs")
    return list(dict.fromkeys(requirement_refs)), list(dict.fromkeys(evidence_refs))


def normalize_features(data: dict[str, Any],
                       context: dict[str, Any]) -> dict[str, Any]:
    """校验并归一化功能清单；不合格时抛 ContractError，由调用方决定重试。"""
    rows = data.get("features") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) < MIN_FEATURES:
        raise ContractError("FEATURE_COUNT",
                            "功能清单至少需要 1 条完整功能，不能为空", "features")
    strict = _strict_protocol(context, rows)
    allowed = None if strict else _allowed_ids(context)
    features: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "功能必须是对象", f"features[{index}]")
        name = str(row.get("name") or "").strip()
        if not (2 <= len(name) <= 24):
            raise ContractError("FEATURE_NAME", "功能名需要 2~24 字",
                                f"features[{index}].name")
        if any(word in name for word in PROCESS_WORDS):
            raise ContractError("FEATURE_NAME", f"功能名仍是过程约束：{name}",
                                f"features[{index}].name")
        if name in seen:
            raise ContractError("FEATURE_NAME", f"功能名重复：{name}",
                                f"features[{index}].name")
        seen.add(name)

        requirement_refs: list[str] = []
        evidence_refs: list[str] = []
        legacy_shape = strict and not any(
            field in row for field in ("requirement_refs", "evidence_refs"))
        if strict and legacy_shape:
            # 兼容旧版 features 形状：旧调用可能只给 source_refs（R/主张/方案），
            # 仍校验类型并拒绝 BDEC 等不适用类型；缺少需求覆盖交由规格映射报告缺口。
            refs = _ref_list(row.get("source_refs"), "source_refs", index)
            index_map = _catalog_index(context)
            for ref in refs:
                meta = index_map.get(ref)
                if meta is None:
                    raise ContractError("FEATURE_REFS", f"来源不存在：{ref}",
                                        f"features[{index}].source_refs", value=ref)
                if meta.get("type") not in {"requirement", "claim", "option"}:
                    raise ContractError(
                        "FEATURE_REF_TYPE",
                        f"引用类型不适用：{ref} 的类型是{meta.get('label') or meta.get('type')}，"
                        "旧版 source_refs 只兼容冻结需求、讨论主张或候选方案；"
                        "行为决策等辅助证据应写入 evidence_refs，不能代替需求覆盖",
                        f"features[{index}].source_refs", value=ref)
                if meta.get("type") == "requirement":
                    requirement_refs.append(ref)
            source_for_output = list(refs)
        elif strict:
            requirement_refs, evidence_refs = _normalize_feature_sources(row, index, context)
            source_for_output = list(requirement_refs)
        else:
            refs = row.get("source_refs")
            if not isinstance(refs, list) or not refs or not all(
                    isinstance(ref, str) for ref in refs):
                raise ContractError("FEATURE_REFS", "每条功能至少一个来源",
                                    f"features[{index}]")
            unknown = [item for item in refs if item not in (allowed or set())]
            if unknown:
                raise ContractError("FEATURE_REFS", f"来源不存在：{unknown[0]}",
                                    f"features[{index}].source_refs")
            source_for_output = list(refs)
            requirement_refs = list(refs)

        module_key, module_name = _feature_module_boundary(row)
        feature: dict[str, Any] = {
            "name": name,
            "description": str(row.get("description") or "").strip() or name,
            "source_refs": source_for_output,
            "inferred": _inferred(row.get("inferred", True), index),
            "priority": (row.get("priority") if row.get("priority") in PRIORITIES
                         else "high"),
        }
        if strict and not legacy_shape:
            feature["requirement_refs"] = list(requirement_refs)
            if evidence_refs:
                feature["evidence_refs"] = list(evidence_refs)
        elif strict and legacy_shape and requirement_refs:
            feature["requirement_refs"] = list(requirement_refs)
        if module_key:
            feature["module_key"] = module_key
        if module_name:
            feature["module_name"] = module_name
        shared_resources = _feature_shared_resources(row, index)
        if shared_resources:
            feature["shared_resources"] = shared_resources
        features.append(feature)
    data["features"] = features
    return data


def _state_path(out_dir: str | Path) -> Path:
    return Path(out_dir) / FEATURES_STATE_FILENAME


def features_fingerprint(payload: Any) -> str:
    """功能清单内容指纹；同版本内容变化后不能复用旧功能或旧评审。"""
    rows = payload.get("features") if isinstance(payload, dict) else None
    canonical = []
    for row in rows or []:
        if isinstance(row, dict):
            canonical.append({key: deepcopy(row[key]) for key in sorted(row)})
    return content_hash(canonical)


def read_features_state(out_dir: str | Path) -> dict[str, Any] | None:
    path = _state_path(out_dir)
    if not path.is_file():
        return None
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_state(out_dir: str | Path, state: dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    write_json(_state_path(out_dir), state)


def _error_payload(error: ContractError) -> dict[str, Any]:
    return {"code": getattr(error, "code", type(error).__name__),
            "message": str(getattr(error, "message", error)),
            "field": getattr(error, "path", ""),
            "expected": getattr(error, "expected", None)}


def load_existing_features(out_dir: str | Path, snapshot: Snapshot,
                           board: Any) -> dict[str, Any] | None:
    """读取并验证已落盘 features.json；缺失、版本不符或失效时返回 None。"""
    path = Path(out_dir) / "features.json"
    if not path.is_file():
        return None
    if int(getattr(snapshot, "hash_version", 2) or 2) < 2:
        # 旧哈希规则不覆盖交付契约；历史产物只读保留，不静默当作当前有效输入。
        return None
    try:
        payload = read_json(path)
        if not isinstance(payload, dict):
            return None
        ref = payload.get("snapshot_ref") if isinstance(payload.get("snapshot_ref"), dict) else {}
        if (str(ref.get("snapshot_id") or "") != str(snapshot.snapshot_id)
                or int(ref.get("version") or 0) != int(snapshot.version)):
            return None
        state = read_features_state(out_dir) or {}
        source = state.get("source") if isinstance(state.get("source"), dict) else {}
        if (str(source.get("snapshot_id") or "") != str(snapshot.snapshot_id)
                or int(source.get("snapshot_version") or 0) != int(snapshot.version)
                or str(source.get("snapshot_hash") or "") != snapshot.hash):
            return None
        recorded_fingerprint = str(state.get("features_hash") or "")
        if not recorded_fingerprint:
            return None
        raw_rows = payload.get("features")
        if not isinstance(raw_rows, list):
            return None
        ids = [str(row.get("id") or "").strip() if isinstance(row, dict) else ""
               for row in raw_rows]
        if any(not item.startswith("F-") for item in ids):
            return None
        normalized = normalize_features(deepcopy(payload), build_context("", snapshot, board))
        rows = normalized.get("features") or []
        if len(rows) != len(ids):
            return None
        for row, item_id in zip(rows, ids):
            row["id"] = item_id
        if features_fingerprint({"features": rows}) != recorded_fingerprint:
            return None
    except (OSError, ValueError, TypeError, ContractError):
        return None
    return normalized


def inherit_features_for_derived_snapshot(out_dir: str | Path, old_snapshot: Snapshot,
                                         snapshot: Snapshot, board: Any, *,
                                         reason: str = "") -> dict[str, Any] | None:
    """验收归一化等协议派生未改变业务内容时，生成新 features 版本而不重调模型。"""
    if not snapshot.inherits_from(old_snapshot):
        return None
    root = Path(out_dir)
    path = root / "features.json"
    if not path.is_file():
        return None
    try:
        payload = read_json(path)
        state = read_features_state(root) or {}
        if not isinstance(payload, dict) or not isinstance(state, dict):
            return None
        ref = payload.get("snapshot_ref") if isinstance(payload.get("snapshot_ref"), dict) else {}
        source = state.get("source") if isinstance(state.get("source"), dict) else {}
        if (str(ref.get("snapshot_id") or "") != str(old_snapshot.snapshot_id)
                or int(ref.get("version") or 0) != int(old_snapshot.version)):
            return None
        if (str(source.get("snapshot_id") or "") != str(old_snapshot.snapshot_id)
                or int(source.get("snapshot_version") or 0) != int(old_snapshot.version)
                or str(source.get("snapshot_hash") or "") != old_snapshot.hash):
            return None
        if str(state.get("features_hash") or "") != features_fingerprint(payload):
            return None
        raw_rows = payload.get("features")
        if not isinstance(raw_rows, list) or not raw_rows:
            return None
        ids = [str(row.get("id") or "").strip() if isinstance(row, dict) else ""
               for row in raw_rows]
        if any(not item.startswith("F-") for item in ids):
            return None
        try:
            normalized = normalize_features(deepcopy(payload), build_context("", snapshot, board))
        except ContractError:
            # 业务快照未变：旧功能清单已校验且哈希一致，保留原业务内容，
            # 只核对需求引用仍指向当前快照，避免恢复链因缺少历史讨论证据而重生成。
            known = snapshot.ids()
            normalized = deepcopy(payload)
            for row in normalized.get("features") or []:
                refs = [str(ref) for ref in (row.get("requirement_refs")
                                             or row.get("source_refs") or [])]
                if any(ref not in known for ref in refs):
                    return None
                row["requirement_refs"] = refs
        rows = normalized.get("features") or []
        if len(rows) != len(ids):
            return None
        for row, item_id in zip(rows, ids):
            row["id"] = item_id
        derivation = {
            "derivation": "acceptance_normalization",
            "reason": reason or "业务内容未变，仅验收解析协议派生",
            "source_snapshot_ref": {"snapshot_id": old_snapshot.snapshot_id,
                                    "version": old_snapshot.version,
                                    "hash": old_snapshot.hash},
            "source_features_hash": str(state.get("features_hash") or ""),
            "model_called": False,
            "at": now_iso(),
        }
        derived = deepcopy(normalized)
        derived["snapshot_ref"] = {"snapshot_id": snapshot.snapshot_id,
                                   "version": snapshot.version, "hash": snapshot.hash}
        derived["derived_from"] = derivation
        archive = root / f"features.v{old_snapshot.version}.json"
        if not archive.exists():
            write_json(archive, payload)
        new_state = deepcopy(state)
        new_state.update({"stage": "features", "status": "validated",
                          "features_hash": features_fingerprint(derived),
                          "source": {**source,
                                     "snapshot_id": snapshot.snapshot_id,
                                     "snapshot_version": snapshot.version,
                                     "snapshot_hash": snapshot.hash},
                          "derived_from": derivation,
                          "updated_at": now_iso()})
        new_state.pop("error", None)
        write_json(path, derived)
        _save_state(root, new_state)
        return derived
    except (OSError, ValueError, TypeError, ContractError):
        return None


def _repair_context(context: dict[str, Any], original: dict[str, Any],
                    last_raw: dict[str, Any], error: ContractError,
                    attempt: int) -> dict[str, Any]:
    catalog = _catalog_for(context)
    requirements = [{"id": row["id"], "type": row["type"],
                     "content": row.get("content", "")}
                    for row in catalog if row.get("type") == "requirement"]
    repair = deepcopy(context)
    repair["_features_stage_managed"] = True
    repair["features_repair"] = {
        "attempt": attempt,
        "error": _error_payload(error),
        "errors": [_error_payload(error)],
        "legal_requirement_catalog": requirements,
        "reference_catalog": catalog,
        "previous_output": last_raw,
        "original_structure": original,
        "instruction": (
            "只修复来源字段 requirement_refs / evidence_refs（兼容 source_refs）；"
            "必须保留原有功能名称、描述、模块分组、优先级、推断标记和共享资源，"
            "不得增删或重排功能，不得重新生成整份功能清单。"
            "requirement_refs 只能选择 reference_catalog 中 type=requirement 的冻结需求编号；"
            "BDEC、CLM、OPT、约束等只能放 evidence_refs，不能代替需求覆盖。"
            "不得自造或猜测需求编号，也不得直接删除引用凑通过。"
        ),
    }
    return repair


def _merge_source_repair(original: dict[str, Any], repaired: Any,
                         context: dict[str, Any]) -> dict[str, Any]:
    """只接受来源字段修复，结构字段一律保留原输出。"""
    index_map = _catalog_index(context)
    rows = repaired.get("features") if isinstance(repaired, dict) else None
    original_rows = original.get("features") if isinstance(original.get("features"), list) else []
    if not isinstance(rows, list) or len(rows) != len(original_rows):
        raise ContractError("FEATURE_REPAIR_STRUCTURE",
                            "来源修复必须返回与原来相同数量的功能条目", "features")
    merged_rows: list[dict[str, Any]] = []
    for index, (old, new) in enumerate(zip(original_rows, rows)):
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise ContractError("FEATURE_REPAIR_STRUCTURE", "功能条目必须是对象",
                                f"features[{index}]")
        if str(new.get("name") or "").strip() != str(old.get("name") or "").strip():
            raise ContractError("FEATURE_REPAIR_STRUCTURE",
                                "来源修复不得修改功能名称或重排功能",
                                f"features[{index}].name")
        for field in ("description", "inferred", "priority", "module_key",
                      "module_name", "module_id", "shared_resources"):
            if field in new and new.get(field) != old.get(field):
                raise ContractError("FEATURE_REPAIR_STRUCTURE",
                                    f"来源修复只允许修改来源字段，不得修改 {field}",
                                    f"features[{index}].{field}")
        original_evidence: list[str] = []
        for field in FEATURE_SOURCE_FIELDS:
            for item in old.get(field) or []:
                meta = index_map.get(str(item))
                if (meta and meta.get("type") != "requirement"
                        and "evidence_refs" in (meta.get("allowed_fields") or [])
                        and str(item) not in original_evidence):
                    original_evidence.append(str(item))
        merged = deepcopy(old)
        for field in FEATURE_SOURCE_FIELDS:
            merged.pop(field, None)
        supplied = False
        for field in FEATURE_SOURCE_FIELDS:
            if field in new:
                merged[field] = deepcopy(new[field])
                supplied = True
        if not supplied:
            raise ContractError("FEATURE_REPAIR_STRUCTURE",
                                "来源修复必须提供 requirement_refs 或 evidence_refs",
                                f"features[{index}].requirement_refs")
        repaired_evidence = {str(item) for item in (merged.get("evidence_refs") or [])}
        dropped = [item for item in original_evidence if item not in repaired_evidence]
        if dropped:
            raise ContractError("FEATURE_REPAIR_STRUCTURE",
                                f"来源修复不得删除已有有效辅助证据：{'、'.join(dropped)}",
                                f"features[{index}].evidence_refs")
        merged_rows.append(merged)
    result = deepcopy(original)
    result["features"] = merged_rows
    return result


def synthesize(idea: str, snapshot: Snapshot, board: Any, agent: Any,
               out_dir: str | Path) -> dict[str, Any]:
    target = Path(out_dir)
    context = build_context(idea, snapshot, board)
    baseline = getattr(board, "baseline", None) if board is not None else None
    baseline = baseline if isinstance(baseline, dict) else {}
    state: dict[str, Any] = {
        "stage": "features",
        "run_id": target.name,
        "source": {
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_version": snapshot.version,
            "snapshot_hash": snapshot.hash,
            "baseline_id": baseline.get("baseline_id") or "",
            "baseline_version": baseline.get("version"),
            "baseline_hash": baseline.get("hash") or "",
        },
        "status": "generating",
        "attempt": 0,
        "raw_output": None,
        "initial_raw_output": None,
        "last_raw_output": None,
        "repair_attempts": [],
        "error": None,
        "created_at": now_iso(),
    }
    _save_state(target, state)
    original: dict[str, Any] | None = None
    last_raw: dict[str, Any] | None = None
    last_error: ContractError | None = None
    normalized: dict[str, Any] | None = None
    for attempt in range(MAX_FEATURE_SOURCE_REPAIRS + 1):
        call_context = context if attempt == 0 else _repair_context(
            context, original or {}, last_raw or {}, last_error or
            ContractError("FEATURE_REFS", "来源错误", "features"), attempt)
        call_context["_features_stage_managed"] = True
        state["attempt"] = attempt + 1
        state["status"] = "generating" if attempt == 0 else "repairing"
        _save_state(target, state)
        try:
            raw = agent.respond("features", FEATURE_ROLE, call_context)
        except ContractError as error:
            state["status"] = "failed"
            state["error"] = _error_payload(error)
            raw_text = getattr(error, "raw_output", None)
            if raw_text:
                state["last_raw_output"] = raw_text
            _save_state(target, state)
            raise
        if not isinstance(raw, dict):
            error = ContractError("FEATURE_OUTPUT", "功能归纳必须返回对象", "features")
            state["status"] = "failed"
            state["error"] = _error_payload(error)
            _save_state(target, state)
            raise error
        if original is None:
            original = deepcopy(raw)
            state["initial_raw_output"] = deepcopy(raw)
        last_raw = deepcopy(raw)
        state["raw_output"] = deepcopy(raw)
        state["last_raw_output"] = deepcopy(raw)
        state["status"] = "raw_saved"
        _save_state(target, state)
        try:
            candidate = raw if attempt == 0 else _merge_source_repair(original, raw, context)
            normalized = normalize_features(deepcopy(candidate), context)
            last_error = None
            break
        except ContractError as error:
            last_error = error
            state["repair_attempts"].append({
                "attempt": attempt + 1,
                "error": _error_payload(error),
                "raw_output": deepcopy(raw),
            })
            if error.code not in REPAIRABLE_FEATURE_CODES or attempt >= MAX_FEATURE_SOURCE_REPAIRS:
                state["status"] = "failed"
                state["error"] = _error_payload(error)
                _save_state(target, state)
                raise
            _save_state(target, state)
            continue
    if last_error is not None or normalized is None:
        raise last_error or ContractError("FEATURE_OUTPUT", "功能归纳没有有效输出", "features")
    features = normalized["features"]
    for index, feature in enumerate(features, 1):
        feature["id"] = f"F-{index:02d}"
    payload = {
        "snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                         "version": snapshot.version},
        "features": features,
        "created_at": now_iso(),
    }
    state["features_hash"] = features_fingerprint(payload)
    write_json(target / "features.json", payload)
    state["status"] = "validated"
    state["error"] = None
    _save_state(target, state)
    return payload


def feature_requirement_refs(feature: dict[str, Any], snapshot: Snapshot) -> list[str]:
    """规格映射复用同一口径：只取类型为冻结需求的直接引用。"""
    if not isinstance(feature, dict):
        return []
    known = snapshot.ids("requirement") if hasattr(snapshot, "ids") else set()
    refs: list[str] = []
    for field in ("requirement_refs", "source_refs"):
        values = feature.get(field)
        if not isinstance(values, list):
            continue
        for item in values:
            text = str(item)
            if text in known and text not in refs:
                refs.append(text)
    return refs
