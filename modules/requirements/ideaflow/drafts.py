"""A/B 两组草案：同一份快照，两套目标函数，互相不可见。

- A 组「交付优先」：用最短路径跑通核心流程，先验证需求是否真实存在；
- B 组「体验优先」：把关键路径压到 3 步内，体验项一次做到位。

隔离方式：每组只拿到 `group_context()` 生成的独立副本，里面只有快照条目和
本组目标，没有另一组的任何内容；生成过程不读写共享的可变对象。
"""

from __future__ import annotations

import re
from pathlib import Path

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from .constraints import NEGATIONS, assess_constraint, deadline_days, forbidden_subjects, headcount, introduces_subject
from .contracts import ContractError
from .estimate import pert
from .roles import Role
from .snapshot import Snapshot
from .storage import content_hash, now_iso, read_json, write_json

SATISFIES = ("full", "partial", "declined")
DESIGN_PROTOCOL_VERSION = "engineering-v1"
MAX_DESIGN_REPAIRS = 2
_DESIGN_FORMAT_CODES = {
    "INVALID_OUTPUT", "INVALID_FIELD", "INVALID_ENUM", "EMPTY_DRAFT",
    "LLM_BAD_JSON", "LLM_BAD_RESPONSE",
}
_DESIGN_PROVIDER_CODES = {
    "CLI_TIMEOUT", "CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_CANCELLED",
    "CLI_CLEANUP_FAILED", "CLI_START_FAILED", "CLI_EXIT_FAILED",
    "MODEL_AUTH_REQUIRED", "MODEL_AUTH_FAILED", "MODEL_QUOTA",
    "LLM_NOT_CONFIGURED", "LLM_UNAVAILABLE", "LLM_REQUEST_FAILED",
}
SATISFIES_LABEL = {"full": "完全满足", "partial": "部分满足", "declined": "不满足"}


@dataclass(frozen=True)
class GroupProfile:
    id: str
    name: str
    objective: str
    posture: str
    overhead: tuple[float, float, float]


GROUPS: dict[str, GroupProfile] = {
    "A": GroupProfile("A", "交付优先",
                      "用最短路径跑通核心流程，先验证需求是否真实存在",
                      "minimal", (2.0, 3.0, 5.0)),
    "B": GroupProfile("B", "体验优先",
                      "把关键路径压到 3 步内，体验项一次做到位",
                      "complete", (4.0, 6.0, 9.0)),
}

# 同一需求上两组的典型取舍；没有命中时退化为通用表述
PLAYBOOK: tuple[dict[str, Any], ...] = (
    {
        "keys": ("支付", "付款", "结算"),
        "a": ("首版不做站内支付，改为线下当面交易并记录成交状态", 1.0, "declined",
              "支付涉及资质与资金安全，首版不承担"),
        "b": ("站内支付 + 担保交易，覆盖下单、付款、放款全流程", 7.0, "full",
              "支付闭环直接决定成交率与复购"),
        "risk_a": "线下交易缺少凭证，纠纷时难以界定责任",
        "risk_b": "需要支付资质与对账机制，合规检查可能拖长工期",
    },
    {
        "keys": ("搜索", "检索"),
        "a": ("按书名关键词搜索，结果按相关度排序", 2.0, "full",
              "搜索只需覆盖找书这一件事"),
        "b": ("关键词 + 标签 + 价格排序 + 搜索建议 + 空结果推荐", 4.5, "full",
              "找书效率直接决定学生是否留下"),
        "risk_a": "只支持精确书名，模糊需求可能找不到",
        "risk_b": "排序与建议需要数据积累，冷启动效果有限",
    },
    {
        "keys": ("发布", "上传", "登记"),
        "a": ("单个表单发布，必填书名、价格与联系方式", 2.0, "full",
              "先保证能发出第一条书讯"),
        "b": ("草稿箱、批量导入、图片压缩与预览", 4.0, "full",
              "发布门槛越低，供给越容易起来"),
        "risk_a": "一次只能发一本，供给增长慢",
        "risk_b": "批量导入需要模板与校验，工期不可控",
    },
    {
        "keys": ("收藏", "关注", "订阅"),
        "a": ("列表页收藏按钮，收藏夹仅列表展示", 1.0, "full",
              "收藏只是辅助动作，不做额外管理"),
        "b": ("收藏夹分组、降价提醒、到货通知", 5.0, "full",
              "提醒是让学生回访的关键触点"),
        "risk_a": "没有提醒，收藏后容易遗忘",
        "risk_b": "提醒依赖后台任务与消息通道",
    },
    {
        "keys": ("自提", "面交", "线下"),
        "a": ("线下当面交易，App 内只记录约见时间与地点", 1.0, "full",
              "线下成交不需要额外系统能力"),
        "b": ("线下面交 + 校内自提点地图与预约时段", 3.5, "full",
              "自提点能显著降低爽约率"),
        "risk_a": "约见信息靠聊天工具传递，容易丢失",
        "risk_b": "自提点需要线下合作，首版难以保证",
    },
    {
        "keys": ("评价", "信用", "评分"),
        "a": ("交易完成后可打一次 1—5 星，不做申诉流程", 1.5, "partial",
              "评分先解决有没有的问题"),
        "b": ("双向评价 + 信用分 + 申诉与仲裁流程", 6.0, "full",
              "信用体系是二手交易长期成立的前提"),
        "risk_a": "没有申诉，恶意差评无法处理",
        "risk_b": "仲裁需要人工介入，运营成本高",
    },
)

GENERIC = {
    "a": ("以最小实现满足：{text}", 2.0, "full", "先覆盖功能，体验项留到后续版本"),
    "b": ("完整体验实现：{text}，补齐引导、空状态与异常提示", 3.5, "full",
          "完整体验直接影响留存"),
}


def group_context(snapshot: Snapshot, profile: GroupProfile,
                  *, features: dict[str, Any] | None = None) -> dict[str, Any]:
    """给某一组的独立上下文：只含快照与本组目标，不含其他组的信息。"""
    product = snapshot.product if isinstance(snapshot.product, dict) else {}
    delivery_contract = (deepcopy(product.get("delivery_contract"))
                         if isinstance(product.get("delivery_contract"), dict) else {})
    app_type = str(delivery_contract.get("app_type") or "")
    capability = str(delivery_contract.get("capability") or "")
    runtime_capabilities: dict[str, Any] = {}
    if app_type == "web":
        if capability == "static_web" or delivery_contract.get("allows_backend") is False:
            runtime_capabilities["backend"] = "none"
            runtime_capabilities["pages"] = "静态页面，可直接以 file:// 打开；不得设计 HTTP 后端"
        else:
            runtime_capabilities["backend"] = (
                "必须提供一个后端模块，导出 handle_request(method: str, path: str, "
                "payload: dict) -> tuple[int, dict]")
            runtime_capabilities["pages"] = "页面入口与访问方式必须与交付契约一致"
        delivery_text = " ".join(
            [str(delivery_contract.get("delivery") or "")]
            + [str(item) for item in delivery_contract.get("required_artifacts") or []])
        runtime_capabilities["multi_page"] = (
            "要求多页面：deliverables.pages 至少两个不同 route/path，"
            "每页有直接访问路径与导航关系；单页多视图不算"
            if any(token in delivery_text for token in
                   ("多页面", "多个页面", "multi_page", "multi-page"))
            else "未强制多页面")
    context = {
        "group": profile.id,
        "objective": profile.objective,
        "posture": profile.posture,
        "runtime_capabilities": runtime_capabilities,
        "rules": [
            "只能引用快照中存在的条目编号",
            "每条明确要求都必须给出本组的选择",
            "与约束冲突时必须写明冲突，不能静默忽略",
            "标为人工裁决的快照条目是已确认答复；与讨论推断或候选范围冲突时采用人工裁决",
            "模块依赖图必须无环且真实反映调用与共享资源关系；若数据访问层与 HTTP 路由/分发互相需要，应拆分为单向依赖模块，或完整声明回调注入契约（注入方、被注入接口、参数、注册/调用时机与方向），不得仅删除依赖边或放宽检查",
            "engineering design 必须基于冻结需求与交付契约：明确模块职责与调用、接口参数/返回/错误、共享资源维护方与访问方式、交付入口与工程路径、未解决的关键设计缺口；不得新增产品功能，不得强行增加不需要的数据层，不得用占位接口代替业务契约",
            "design.modules 必须使用 features 中给定的 module_key / module_name 作为模块边界键，覆盖每个功能模块；可另加必要的技术支撑模块，但不得把每个需求的全部接口复制到每个模块，也不得让一个模块的接口承担无关模块职责",
            "deliverables.required 中每一项必须以 category 保留 delivery_contract.required_artifacts 的原文类别，并给出对应相对 path；没有 required_artifacts 时也需给出 entry 和必需文件路径；每个必需文件/页面/静态资源/初始数据路径必须被某模块 write_paths 覆盖，可写 module_id 绑定产出模块；runtime_generated 必须使用 {path, module_id, mechanism}；Web 服务若启动入口与 HTTP 接口后端不是同一模块，必须在 deliverables.startup 写明 entry_module、backend_module 和 connection",
            "design_gaps 仅登记尚未解决且影响实现的设计缺口，每个缺口使用对象 {question, blocking: true|false, requirement_ids}；已澄清说明或普通建议不要标 blocking=true",
            "已登记运行能力见 runtime_capabilities：设计必须在现有模块/接口中显式满足，不能满足时写入 design_gaps，不能等待转换阶段另补默认模块",
        ],
        "delivery_contract": delivery_contract,
        "reference_ids": {
            "requirement_ids": [str(item["id"]) for item in snapshot.items
                                if item.get("type") == "requirement"],
            "constraint_refs": [str(item["id"]) for item in snapshot.items
                                if item.get("type") == "constraint"],
        },
        "snapshot": {
            "snapshot_id": snapshot.snapshot_id,
            "version": snapshot.version,
            "hash": snapshot.hash,
            "items": [
                {key: item[key] for key in
                 ("id", "type", "text", "priority", "acceptance")}
                for item in snapshot.items
            ],
        },
    }
    if isinstance(features, dict) and isinstance(features.get("features"), list):
        context["features"] = [{
            key: deepcopy(row.get(key)) for key in
            ("id", "name", "description", "requirement_refs", "evidence_refs",
             "source_refs", "module_key", "module_name")
            if row.get(key) not in (None, [], "")
        } for row in features["features"] if isinstance(row, dict)]
    return context


DESIGN_KEYS = (
    "modules", "design_modules", "interfaces", "shared_resources",
    "deliverables", "delivery", "layout", "project_layout",
    "design_gaps", "open_design_items", "gaps",
)


def normalize_design(raw: dict[str, Any] | None) -> dict[str, Any]:
    """保留并归一化草案中的工程设计边界；旧草案没有该字段时返回空对象。"""
    if not isinstance(raw, dict):
        return {}
    source = raw.get("design") if isinstance(raw.get("design"), dict) else {}
    design = deepcopy(source)
    for key in DESIGN_KEYS:
        if key in raw and key not in design:
            design[key] = deepcopy(raw[key])
    if "design_modules" in design and "modules" not in design:
        design["modules"] = design.pop("design_modules")
    if "delivery" in design and "deliverables" not in design:
        design["deliverables"] = design.pop("delivery")
    if "project_layout" in design and "deliverables" not in design:
        design["deliverables"] = design.pop("project_layout")
    if "layout" in design and "deliverables" not in design:
        design["deliverables"] = design.pop("layout")
    if "open_design_items" in design and "design_gaps" not in design:
        design["design_gaps"] = design.pop("open_design_items")
    if "gaps" in design and "design_gaps" not in design:
        design["design_gaps"] = design.pop("gaps")
    modules = design.get("modules")
    if isinstance(modules, dict):
        rows = []
        for key, row in modules.items():
            if isinstance(row, dict):
                rows.append({"module_key": key, **deepcopy(row)})
            elif isinstance(row, str):
                rows.append({"module_key": key, "responsibility": row})
        design["modules"] = rows
    elif modules is not None and not isinstance(modules, list):
        design.pop("modules", None)
    if isinstance(design.get("interfaces"), dict):
        design["interfaces"] = [
            {"name": key, **(deepcopy(row) if isinstance(row, dict) else {"operation": str(row)})}
            for key, row in design["interfaces"].items()
        ]
    if isinstance(design.get("shared_resources"), dict):
        design["shared_resources"] = [
            {"id": key, **(deepcopy(row) if isinstance(row, dict) else {"contract": row})}
            for key, row in design["shared_resources"].items()
        ]
    return design


def _design_module_key(row: dict[str, Any], index: int = 1) -> str:
    for field in ("module_key", "module_id", "group_key", "component_key"):
        value = row.get(field)
        if str(value or "").strip():
            return str(value).strip()
    value = str(row.get("name") or row.get("module_name") or "").strip()
    return value or f"__design_module_{index}"


def _design_module_index(design: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    modules = design.get("modules") if isinstance(design, dict) else []
    for position, row in enumerate(modules or [], 1):
        if not isinstance(row, dict):
            continue
        key = _design_module_key(row, position)
        index[key.casefold()] = row
    return index


def design_reference_catalog(design: dict[str, Any]) -> dict[str, Any]:
    """记录稳定 module_key 与公开接口目录；引用只能按目录精确解析。"""
    modules = design.get("modules") if isinstance(design, dict) else []
    rows = []
    keys: list[str] = []
    seen: set[str] = set()
    for position, row in enumerate(modules or [], 1):
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", f"第 {position} 个设计模块必须是对象", "modules")
        key = _design_module_key(row, position)
        folded = key.casefold()
        if folded in seen:
            raise ContractError("DESIGN_DUPLICATE_MODULE_KEY",
                                f"设计模块键重复：{key}", "modules")
        seen.add(folded)
        keys.append(key)
        interfaces = []
        for item in row.get("interfaces") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("interface_id") or "").strip()
            if name:
                interfaces.append({
                    "name": name,
                    "interface_id": str(item.get("interface_id") or f"{key}:{name}"),
                })
        rows.append({
            "module_key": key,
            "name": str(row.get("name") or key),
            "kind": str(row.get("kind") or row.get("module_kind") or "business"),
            "public_interfaces": interfaces,
        })
    return {"modules": rows, "module_keys": keys}


def _patch_path_allowed(allowed_paths: Iterable[str] | None, path: str) -> bool:
    allowed = [str(item).strip() for item in (allowed_paths or []) if str(item).strip()]
    if not allowed:
        return True
    return any(path == item or path.startswith(item + ".") or item.startswith(path + ".")
               for item in allowed)


def _merge_dict(base: Any, patch: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base) if isinstance(base, dict) else {}
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_dict(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _rename_module_refs(design: dict[str, Any], old: str, new: str) -> None:
    old_folded = old.casefold()

    def replace_value(value: Any) -> Any:
        if isinstance(value, str):
            return new if value.casefold() == old_folded else value
        if isinstance(value, list):
            return [replace_value(item) for item in value]
        if isinstance(value, dict):
            return {key: replace_value(item) for key, item in value.items()}
        return value

    for row in design.get("modules") or []:
        if isinstance(row, dict):
            if _design_module_key(row).casefold() == old_folded:
                row["module_key"] = new
            for field in ("calls", "depends_on"):
                if isinstance(row.get(field), list):
                    row[field] = [new if str(item).casefold() == old_folded else item
                                  for item in row[field]]
    for resource in design.get("shared_resources") or []:
        if not isinstance(resource, dict):
            continue
        for field in ("owner_module", "owner", "maintainer", "provider", "consumer_module"):
            value = resource.get(field)
            if isinstance(value, str) and value.casefold() == old_folded:
                resource[field] = new
        for field in ("consumers", "consumer_modules"):
            value = resource.get(field)
            if isinstance(value, list):
                resource[field] = [new if str(item).casefold() == old_folded else item
                                   for item in value]
    deliverables = design.get("deliverables")
    if isinstance(deliverables, dict):
        design["deliverables"] = replace_value(deliverables)
    catalog = design.get("reference_catalog")
    if isinstance(catalog, dict):
        for row in catalog.get("modules") or []:
            if isinstance(row, dict) and str(row.get("module_key") or "").casefold() == old_folded:
                row["module_key"] = new
        catalog["module_keys"] = [
            new if str(key).casefold() == old_folded else key
            for key in catalog.get("module_keys") or []
        ]


def apply_design_patch(current_design: dict[str, Any] | None,
                       patch: dict[str, Any], *,
                       allowed_paths: Iterable[str] | None = None) -> dict[str, Any]:
    """按 module_key/resource_id 应用局部补丁；未提及字段保持原值。"""
    if not isinstance(patch, dict):
        raise ContractError("INVALID_OUTPUT", "设计补丁必须是 JSON 对象", "design_patch")
    candidate = deepcopy(current_design) if isinstance(current_design, dict) else {}
    modules = candidate.get("modules")
    if not isinstance(modules, list):
        modules = []
        candidate["modules"] = modules
    allowed = list(allowed_paths or [])

    def require(path: str) -> None:
        if not _patch_path_allowed(allowed, path):
            raise ContractError("PATCH_PATH_NOT_ALLOWED",
                                f"设计补丁试图修改未授权路径：{path}", path)

    renames = patch.get("rename_modules") or patch.get("module_renames") or []
    if renames:
        require("design.modules")
        if not isinstance(renames, list):
            raise ContractError("INVALID_FIELD", "rename_modules 必须是数组", "rename_modules")
        for item in renames:
            if not isinstance(item, dict):
                raise ContractError("INVALID_FIELD", "模块改名项必须是对象", "rename_modules")
            old = str(item.get("from") or item.get("module_key") or item.get("old_key") or "").strip()
            new = str(item.get("to") or item.get("new_module_key") or item.get("new_key") or "").strip()
            if not old or not new:
                raise ContractError("INVALID_FIELD", "模块改名必须提供 from 与 to", "rename_modules")
            index = _design_module_index(candidate)
            if old.casefold() not in index:
                raise ContractError("UNKNOWN_MODULE_REF",
                                    f"模块改名引用了目录外模块：{old}", "rename_modules")
            if new.casefold() in index and new.casefold() != old.casefold():
                raise ContractError("INVALID_FIELD", f"目标模块键已存在：{new}", "rename_modules")
            _rename_module_refs(candidate, old, new)

    added = patch.get("add_modules") or []
    if added:
        require("design.modules")
        if not isinstance(added, list):
            raise ContractError("INVALID_FIELD", "add_modules 必须是数组", "add_modules")
        index = _design_module_index(candidate)
        for item in added:
            if not isinstance(item, dict):
                raise ContractError("INVALID_FIELD", "新增模块必须是对象", "add_modules")
            key = _design_module_key(item)
            if not str(item.get("module_key") or "").strip():
                raise ContractError("INVALID_FIELD", "新增模块必须显式提供 module_key", "add_modules")
            if key.casefold() in index:
                raise ContractError("DESIGN_DUPLICATE_MODULE_KEY",
                                    f"模块键已存在：{key}", "add_modules")
            modules.append(deepcopy(item))
            index[key.casefold()] = modules[-1]

    updates = patch.get("modules") or []
    if updates:
        if not isinstance(updates, list):
            raise ContractError("INVALID_FIELD", "modules 补丁必须是数组", "modules")
        index = _design_module_index(candidate)
        for position, item in enumerate(updates, 1):
            if not isinstance(item, dict):
                raise ContractError("INVALID_FIELD", "模块补丁项必须是对象", f"modules[{position}]")
            key = str(item.get("module_key") or "").strip()
            if not key:
                raise ContractError("INVALID_FIELD", "模块补丁项必须提供 module_key",
                                    f"modules[{position}].module_key")
            target = index.get(key.casefold())
            if target is None:
                raise ContractError("UNKNOWN_MODULE_REF",
                                    f"模块补丁引用了目录外模块：{key}", f"modules[{position}]")
            for field, value in item.items():
                if field == "module_key":
                    continue
                require(f"design.modules.{field}")
                target[field] = deepcopy(value)

    removed = patch.get("remove_modules") or []
    if removed:
        require("design.modules")
        if not isinstance(removed, list):
            raise ContractError("INVALID_FIELD", "remove_modules 必须是数组", "remove_modules")
        old_keys = {str(item.get("module_key") if isinstance(item, dict) else item).strip().casefold()
                    for item in removed if str(item).strip()}
        kept = []
        for row in modules:
            if isinstance(row, dict) and _design_module_key(row).casefold() in old_keys:
                continue
            kept.append(row)
        candidate["modules"] = modules = kept
        for row in modules:
            if not isinstance(row, dict):
                continue
            for field in ("calls", "depends_on"):
                if isinstance(row.get(field), list):
                    row[field] = [item for item in row[field]
                                  if str(item).casefold() not in old_keys]
        resources = []
        for resource in candidate.get("shared_resources") or []:
            if not isinstance(resource, dict):
                continue
            owner = str(resource.get("owner_module") or "").casefold()
            if owner and owner in old_keys:
                continue
            for field in ("consumers", "consumer_modules"):
                if isinstance(resource.get(field), list):
                    resource[field] = [item for item in resource[field]
                                       if str(item).casefold() not in old_keys]
            resources.append(resource)
        candidate["shared_resources"] = resources

    resource_updates = patch.get("shared_resources")
    if resource_updates is not None:
        require("design.shared_resources")
        if not isinstance(resource_updates, list):
            raise ContractError("INVALID_FIELD", "shared_resources 补丁必须是数组",
                                "shared_resources")
        resources = candidate.get("shared_resources")
        if not isinstance(resources, list):
            resources = []
            candidate["shared_resources"] = resources
        by_id = {str(row.get("id") or row.get("resource_id") or "").casefold(): row
                 for row in resources if isinstance(row, dict)}
        for position, item in enumerate(resource_updates, 1):
            if not isinstance(item, dict):
                raise ContractError("INVALID_FIELD", "共享资源补丁项必须是对象",
                                    f"shared_resources[{position}]")
            rid = str(item.get("id") or item.get("resource_id") or "").strip()
            if not rid:
                raise ContractError("INVALID_FIELD", "共享资源补丁项必须提供资源 id",
                                    f"shared_resources[{position}].id")
            target = by_id.get(rid.casefold())
            if target is None:
                target = {"id": rid}
                resources.append(target)
                by_id[rid.casefold()] = target
            for field, value in item.items():
                if field in {"id", "resource_id"}:
                    continue
                target[field] = deepcopy(value)

    if "deliverables" in patch:
        deliverables_patch = patch.get("deliverables")
        if not isinstance(deliverables_patch, dict):
            raise ContractError("INVALID_FIELD", "deliverables 补丁必须是对象", "deliverables")
        for subkey, value in deliverables_patch.items():
            require(f"design.deliverables.{subkey}")
        existing = candidate.get("deliverables")
        candidate["deliverables"] = _merge_dict(existing, deliverables_patch)

    if "design_gaps" in patch:
        require("design.design_gaps")
        gaps = patch.get("design_gaps")
        if not isinstance(gaps, list):
            raise ContractError("INVALID_FIELD", "design_gaps 必须是数组", "design_gaps")
        candidate["design_gaps"] = deepcopy(gaps)

    handled = {"modules", "add_modules", "rename_modules", "module_renames",
               "remove_modules", "shared_resources", "deliverables", "design_gaps"}
    for key, value in patch.items():
        if key in handled or key in {"mode", "replace_design"}:
            continue
        require(f"design.{key}")
        if isinstance(value, dict) and isinstance(candidate.get(key), dict):
            candidate[key] = _merge_dict(candidate[key], value)
        else:
            candidate[key] = deepcopy(value)
    candidate["reference_catalog"] = design_reference_catalog(candidate)
    return candidate


def _validate_full_design(design: dict[str, Any], current_design: dict[str, Any],
                          raw: dict[str, Any]) -> None:
    modules = design.get("modules")
    if not isinstance(modules, list) or not modules:
        raise ContractError("INVALID_FIELD", "完整设计替换缺少 modules 数组", "modules")
    seen: set[str] = set()
    keys: list[str] = []
    for index, row in enumerate(modules, 1):
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", f"第 {index} 个模块必须是对象", "modules")
        key = str(row.get("module_key") or "").strip()
        if not key:
            raise ContractError("INVALID_FIELD", "完整设计模块缺少 module_key", "modules")
        folded = key.casefold()
        if folded in seen:
            raise ContractError("DESIGN_DUPLICATE_MODULE_KEY", f"模块键重复：{key}", "modules")
        seen.add(folded)
        keys.append(key)
        if not str(row.get("name") or "").strip():
            raise ContractError("INVALID_FIELD", f"模块 {key} 缺少名称", "modules")
        if not str(row.get("responsibility") or "").strip():
            raise ContractError("INVALID_FIELD", f"模块 {key} 缺少职责", "modules")
    old_keys = {_design_module_key(row, index).casefold()
                for index, row in enumerate(current_design.get("modules") or [], 1)
                if isinstance(row, dict)}
    new_keys = {key.casefold() for key in keys}
    declared = bool(raw.get("declare_module_changes") or raw.get("module_changes")
                    or design.get("module_changes"))
    if old_keys and old_keys != new_keys and not declared:
        raise ContractError(
            "MODULE_CHANGE_UNDECLARED",
            "完整设计替换改变了模块集合，必须显式声明新增/删除/改名模块", "modules")


def apply_design_response(current_design: dict[str, Any] | None, raw: Any, *,
                          allowed_paths: Iterable[str] | None = None) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise ContractError("INVALID_OUTPUT", "设计补齐输出必须是 JSON 对象", "design")
    patch = None
    for key in ("design_patch", "patch"):
        if isinstance(raw.get(key), dict):
            patch = raw[key]
            break
    if patch is None and str(raw.get("mode") or "").casefold() == "patch" and isinstance(
            raw.get("design"), dict):
        patch = raw["design"]
    if patch is not None:
        return "patch", apply_design_patch(current_design, patch, allowed_paths=allowed_paths)
    raw_design = raw.get("design") if isinstance(raw.get("design"), dict) else {}
    if not raw_design:
        raise ContractError("INVALID_FIELD", "design 补齐输出缺少 design 对象", "design")
    if allowed_paths is not None and list(allowed_paths) and not _patch_path_allowed(
            allowed_paths, "design.modules"):
        raise ContractError("PATCH_PATH_NOT_ALLOWED",
                            "当前允许路径不包含模块设计，不能完整替换 draft.design", "design")
    design = normalize_design(raw)
    if not design:
        raise ContractError("INVALID_FIELD", "design 补齐输出缺少 design 对象", "design")
    _validate_full_design(design, current_design or {}, raw)
    design["reference_catalog"] = design_reference_catalog(design)
    return "replace", design


def _looks_like_path(value: Any) -> bool:
    text = str(value or "").strip().replace("\\", "/")
    if not text:
        return False
    return (("/" in text or "." in text)
            or text.isascii() and all(ch.isalnum() or ch in "_-." for ch in text)) and not any(
                ch in text for ch in " \t\n")


def _offline_deliverables(snapshot: Snapshot) -> dict[str, Any]:
    """离线草案给出可检查的示例工程路径；真实模型草案应自行给出设计路径。"""
    try:
        from .spec import frozen_delivery_contract
        contract = frozen_delivery_contract(snapshot)
    except Exception:
        contract = {}
    app_type = str(contract.get("app_type") or "cli")
    capability = str(contract.get("capability") or "")
    delivery = str(contract.get("delivery") or "")
    entry = str(contract.get("entry") or "").strip()
    if not _looks_like_path(entry):
        entry = ("index.html" if capability == "static_web" and delivery == "single_file"
                 else ("web/index.html" if app_type == "web" else "main.py"))
    required: list[dict[str, Any]] = [{
        "kind": "entry", "category": "用户启动入口", "path": entry,
        "required": True, "runtime_generated": False,
    }]
    if app_type == "web" and not (capability == "static_web" and delivery == "single_file"):
        required.append({
            "kind": "page", "category": "页面入口", "route": "/",
            "path": "web/index.html", "required": True,
            "runtime_generated": False,
        })
        required.append({
            "kind": "backend", "category": "本地后端", "path": "web_backend.py",
            "required": True, "runtime_generated": False,
        })
    for raw in contract.get("required_artifacts") or []:
        text = str(raw).strip()
        if not text:
            continue
        if _looks_like_path(text):
            path = text.replace("\\", "/")
            if not any(row.get("path") == path for row in required):
                required.append({"kind": "artifact", "category": text,
                                 "path": path, "required": True,
                                 "runtime_generated": False})
            continue
        if any(row.get("category") == text for row in required):
            continue
        if "前端" in text or "页面" in text:
            path = "index.html" if delivery == "single_file" else "web/index.html"
        elif "样式" in text:
            path = "web/style.css"
        elif "后端" in text:
            path = "web_backend.py"
        elif "数据" in text or "文件库" in text:
            path = "data/"
        elif "启动" in text:
            path = entry
        else:
            path = "artifacts/"
        if not any(row.get("path") == path and row.get("category") == text
                   for row in required):
            required.append({"kind": "artifact", "category": text,
                             "path": path, "required": True,
                             "runtime_generated": False})
    single_file_web = (app_type == "web" and capability == "static_web"
                       and delivery == "single_file")
    return {
        "entry": entry,
        "required": required,
        "pages": ([] if single_file_web else
                  ([{"route": "/", "path": "web/index.html"}] if app_type == "web" else [])),
        "static_assets": ([] if single_file_web else
                          (["web/app.js"] if app_type == "web" else [])),
        "seed_data": [],
        "runtime_generated": [],
    }


def _offline_design(snapshot: Snapshot, decisions: list[dict[str, Any]],
                    features: dict[str, Any] | None = None) -> dict[str, Any]:
    """无模型时的确定性草案设计：业务模块 + 交付契约要求的技术支撑模块。"""
    contract = {}
    product = snapshot.product if isinstance(snapshot.product, dict) else {}
    if isinstance(product.get("delivery_contract"), dict):
        contract = product["delivery_contract"]
    try:
        from .spec import frozen_delivery_contract
        contract = frozen_delivery_contract(snapshot)
    except Exception:
        pass
    app_type = str(contract.get("app_type") or "cli")
    capability = str(contract.get("capability") or "")
    static = capability == "static_web" or contract.get("allows_backend") is False
    deliverables = _offline_deliverables(snapshot)
    from .spec import (_interfaces, _req_digest, _requires_multipage, command_for,
                       interface_is_placeholder, normalize_design_interface)
    digest = _req_digest(snapshot)
    if app_type == "web" and _requires_multipage(snapshot, contract):
        pages = list(deliverables.get("pages") or [])
        if len(pages) < 2:
            pages = [
                {"id": "home", "route": "/", "path": "web/index.html",
                 "navigation": ["main"], "direct_access": True},
                {"id": "main", "route": "/main", "path": "web/main.html",
                 "navigation": ["home"], "direct_access": True},
            ]
            deliverables["pages"] = pages
    modules: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    feature_rows = (features.get("features") if isinstance(features, dict) else None) or []
    if feature_rows:
        grouped: dict[str, dict[str, Any]] = {}
        for index, feature in enumerate(feature_rows, 1):
            if not isinstance(feature, dict):
                continue
            key = str(feature.get("module_key") or feature.get("module_name")
                      or f"__feature__{index}").strip()
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "module_key": key,
                    "name": str(feature.get("module_name") or feature.get("name")
                                or f"功能模块 {index}").strip(),
                    "refs": [],
                    "descriptions": [],
                    "paths": [],
                    "features": [],
                    "shared_resources": [],
                }
                grouped[key] = entry
                groups.append(entry)
            refs = [str(ref) for ref in (feature.get("requirement_refs")
                                          or feature.get("source_refs")
                                          or feature.get("requirement_ids") or [])
                    if str(ref).strip()]
            for ref in refs:
                if ref not in entry["refs"]:
                    entry["refs"].append(ref)
            if str(feature.get("description") or feature.get("name") or "").strip():
                entry["descriptions"].append(
                    str(feature.get("description") or feature.get("name")).strip())
            _, paths = command_for(f"{feature.get('name') or ''} {feature.get('description') or ''}")
            for path in paths:
                if path not in entry["paths"]:
                    entry["paths"].append(path)
            for resource in feature.get("shared_resources") or []:
                if resource not in entry["shared_resources"]:
                    entry["shared_resources"].append(resource)
            entry["features"].append(feature)
    else:
        for index, item in enumerate(snapshot.requirements, 1):
            rid = str(item.get("id") or f"R-{index:02d}")
            _, paths = command_for(str(item.get("text") or ""))
            groups.append({
                "module_key": rid,
                "name": str(item.get("name") or item.get("text") or rid).strip()[:24] or rid,
                "refs": [rid],
                "descriptions": [str(item.get("text") or "").strip()],
                "paths": list(paths),
                "features": [],
            })
    req_lookup = {str(item.get("id") or ""): item for item in snapshot.requirements}
    valid_req_ids = set(req_lookup)
    covered_refs: set[str] = set()
    kept_groups: list[dict[str, Any]] = []
    unassigned_groups: list[dict[str, Any]] = []
    for group in groups:
        group["refs"] = [ref for ref in group["refs"] if ref in valid_req_ids]
        if not group["refs"]:
            unassigned_groups.append(group)
            continue
        for ref in group["refs"]:
            covered_refs.add(ref)
        kept_groups.append(group)
    for group in unassigned_groups:
        available = [rid for rid in req_lookup if rid not in covered_refs]
        if not available:
            break
        rid = available[0]
        group["refs"] = [rid]
        covered_refs.add(rid)
        kept_groups.append(group)
    for index, item in enumerate(snapshot.requirements, 1):
        rid = str(item.get("id") or f"R-{index:02d}")
        if rid in covered_refs:
            continue
        kept_groups.append({
            "module_key": rid,
            "name": str(item.get("name") or item.get("text") or rid).strip()[:24] or rid,
            "refs": [rid],
            "descriptions": [str(item.get("text") or "").strip()],
            "paths": [],
            "features": [],
            "shared_resources": [],
        })
    groups = kept_groups
    for index, group in enumerate(groups, 1):
        refs = list(group["refs"])
        interfaces = []
        if group["features"]:
            for feature_index, feature in enumerate(group["features"], 1):
                text = f"{feature.get('name') or ''} {feature.get('description') or ''}".strip()
                for raw in _interfaces(text, feature_index, legacy=False):
                    if interface_is_placeholder(raw):
                        continue
                    normalized = normalize_design_interface(
                        raw, module={"requirement_ids": refs},
                        operation_hint=str(feature.get("description") or ""))
                    if normalized is None:
                        continue
                    if not normalized.get("requirement_ids"):
                        normalized["requirement_ids"] = list(refs)
                    interfaces.append(normalized)
            if interfaces:
                modules.append({
                    "module_key": group["module_key"],
                    "name": group["name"],
                    "kind": "business",
                    "responsibility": "；".join(dict.fromkeys(
                        group["descriptions"] or [group["name"]])).strip() or group["name"],
                    "requirement_ids": refs,
                    "interfaces": interfaces,
                    "write_paths": list(group["paths"]),
                    **({"shared_resources": list(group.get("shared_resources") or [])}
                       if group.get("shared_resources") else {}),
                })
                continue
        for ref_index, ref in enumerate(refs, 1):
            item = req_lookup.get(ref) or {}
            acceptance_ids = [str(value) for value in (item.get("acceptance_ids") or [])
                              if str(value).strip()]
            operation = (str(item.get("text") or "").strip()
                         or "；".join(group["descriptions"][:2]) or group["name"])
            legacy = _interfaces(str(item.get("text") or group["name"]), ref_index)
            if (legacy and not group["features"]
                    and not re.match(r"^handle\d+$", str(legacy[0].get("name") or ""), re.I)):
                row = legacy[0]
                params_text = str(row.get("input") or "").strip("{} ")
                parameters = [{"name": part.strip(), "type": "str"}
                              for part in params_text.split(",") if part.strip()]
                interfaces.append({
                    "name": str(row.get("name") or f"execute_{ref.lower().replace('-', '_')}"),
                    "operation": operation,
                    "caller": str(row.get("caller") or "命令入口"),
                    "signature": str(row.get("signature") or ""),
                    "parameters": parameters or [{"name": "payload", "type": "dict"}],
                    "returns": {"type": str(row.get("output") or "dict"),
                                "description": str(row.get("output_contract") or "处理结果")},
                    "errors": [{"condition": "输入不合法", "message": "返回明确错误信息"}],
                    "requirement_ids": [ref],
                    "acceptance_ids": acceptance_ids,
                    "input": str(row.get("input") or ""),
                    "output": str(row.get("output") or ""),
                    "input_contract": str(row.get("input_contract") or ""),
                    "output_contract": str(row.get("output_contract") or ""),
                })
                continue
            interfaces.append({
                "name": f"execute_{ref.lower().replace('-', '_')}",
                "operation": f"处理需求 {ref}：{operation}",
                "caller": "页面交互" if app_type == "web" else "命令入口",
                "signature": f"execute_{ref.lower().replace('-', '_')}(request: dict) -> dict",
                "parameters": [{
                    "name": "request", "type": "dict",
                    "description": "按冻结需求组织的业务输入对象；包含该操作需要的字段",
                }],
                "returns": {
                    "type": "dict",
                    "description": "包含处理结果、状态与错误信息的结构化对象",
                },
                "errors": [{
                    "condition": "输入不满足前置条件、业务规则或数据不存在",
                    "message": "返回明确错误信息，不修改已有数据",
                }],
                "requirement_ids": [ref],
                "acceptance_ids": acceptance_ids,
                "input": "request: dict",
                "output": "dict",
                "input_contract": "request: dict；包含该需求操作所需的业务字段",
                "output_contract": "dict；包含处理结果、状态与错误信息",
            })
        modules.append({
            "module_key": group["module_key"],
            "name": group["name"],
            "kind": "business",
            "responsibility": "；".join(dict.fromkeys(
                group["descriptions"] or [group["name"]])).strip() or group["name"],
            "requirement_ids": refs,
            "interfaces": interfaces,
            "write_paths": list(group["paths"]),
            **({"shared_resources": list(group.get("shared_resources") or [])}
               if group.get("shared_resources") else {}),
        })
    for module in modules:
        if module.get("kind") != "business":
            continue
        choices = [str(row.get("choice") or "").strip() for row in decisions
                   if set(row.get("requirement_ids") or []) & set(module.get("requirement_ids") or [])
                   and str(row.get("choice") or "").strip()]
        if choices:
            module["responsibility"] = "；".join(dict.fromkeys(choices))
    if app_type == "web" and static and contract.get("delivery") == "single_file":
        target_entry = str(deliverables.get("entry") or "index.html")
        if modules and not any(target_entry in (m.get("write_paths") or []) for m in modules):
            modules[0]["write_paths"] = [target_entry]
    req_ids = [str(item.get("id") or "") for item in snapshot.requirements
               if str(item.get("id") or "")]
    required_paths = [str(row.get("path") or "") for row in deliverables.get("required") or []
                      if isinstance(row, dict) and str(row.get("path") or "")]
    def _deliv_path(row: Any) -> str:
        if isinstance(row, str):
            return row.strip()
        if isinstance(row, dict):
            return str(row.get("path") or "").strip()
        return ""

    page_paths = [_deliv_path(row) for row in deliverables.get("pages") or []]
    page_paths = [path for path in page_paths if path]
    page_paths.extend(path for path in required_paths
                      if path.lower().endswith((".html", ".htm")) and path not in page_paths)
    static_paths = [_deliv_path(row) for row in deliverables.get("static_assets") or []]
    static_paths = [path for path in static_paths if path]
    static_paths.extend(path for path in required_paths
                        if path.lower().endswith((".js", ".mjs", ".css"))
                        and path not in static_paths)
    js_paths = [path for path in static_paths if path.lower().endswith((".js", ".mjs"))]
    css_paths = [path for path in static_paths if path.lower().endswith(".css")]
    backend_paths = [path for path in required_paths if path.endswith(".py")]
    entry_path = str(deliverables.get("entry") or "")
    if app_type == "web" and not static:
        backend = "web_backend.py" if "web_backend.py" in backend_paths or not backend_paths else backend_paths[0]
        modules.append({
            "module_key": "web_backend",
            "name": "Web 接口后端",
            "kind": "support",
            "necessity": "为已登记的 web_service 运行能力提供 HTTP 接口边界",
            "source": "delivery_contract.capability=web_service",
            "responsibility": f"技术支撑模块：解析 HTTP 方法与路径、校验输入并调用业务模块，覆盖已审查需求：{digest}，返回状态码与 JSON 响应",
            "requirement_ids": [],
            "interfaces": [{
                "name": "handle_request",
                "operation": "处理 Web HTTP 请求并分发到业务模块",
                "caller": "Web 入口",
                "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
                "input": "method: str, path: str, payload: dict",
                "output": "(status: int, body: dict)",
                "parameters": [{"name": "method", "type": "str"},
                               {"name": "path", "type": "str"},
                               {"name": "payload", "type": "dict"}],
                "returns": {"type": "tuple[int, dict]", "description": "状态码与 JSON 响应体"},
                "errors": [{"condition": "请求参数非法", "message": "返回 400 及错误信息"}],
                "requirement_ids": [],
                "acceptance_ids": [],
            }],
            "write_paths": [path for path in [backend, *backend_paths] if path],
            "calls": [m["module_key"] for m in modules if m.get("kind") == "business"],
        })
        if page_paths:
            modules.append({
                "module_key": "web_page",
                "name": "Web 页面结构",
                "kind": "support",
                "necessity": "为浏览器提供可加载的页面入口与角色导航",
                "source": "delivery_contract.required_artifacts 页面入口",
                "responsibility": f"技术支撑模块：承载页面展示、导航与交互控件并引用前端资源，覆盖已审查需求：{digest}",
                "requirement_ids": [],
                "interfaces": [{
                    "name": "pageShell",
                    "operation": "渲染页面结构与导航",
                    "caller": "浏览器",
                    "parameters": [{"name": "request", "type": "dict",
                                    "description": "页面路由与当前身份"}],
                    "returns": {"type": "str", "description": "HTML 页面结构"},
                    "errors": [{"condition": "路由不存在", "message": "返回 404"}],
                    "requirement_ids": [], "acceptance_ids": [],
                }],
                "write_paths": page_paths,
                "calls": ["web_backend"],
            })
        if js_paths:
            modules.append({
                "module_key": "web_script",
                "name": "Web 前端脚本",
                "kind": "support",
                "necessity": "把页面交互连接到 HTTP 接口并更新页面状态",
                "source": "delivery_contract.required_artifacts 前端资源",
                "responsibility": f"技术支撑模块：实现页面交互、状态更新与接口调用，覆盖已审查需求：{digest}",
                "requirement_ids": [],
                "interfaces": [{
                    "name": "appRuntime",
                    "operation": "绑定页面事件并调用后端接口",
                    "caller": "浏览器",
                    "parameters": [{"name": "event", "type": "dict",
                                    "description": "页面事件与表单数据"}],
                    "returns": {"type": "dict", "description": "页面状态更新结果"},
                    "errors": [{"condition": "接口失败", "message": "显示错误提示"}],
                    "requirement_ids": [], "acceptance_ids": [],
                }],
                "write_paths": js_paths,
                "calls": ["web_page", "web_backend"],
            })
        if css_paths:
            modules.append({
                "module_key": "web_style",
                "name": "Web 页面样式",
                "kind": "support",
                "necessity": "交付契约要求独立样式产物以提供清晰排版与错误提示",
                "source": "delivery_contract.required_artifacts 前端资源",
                "responsibility": f"技术支撑模块：提供页面排版、状态与错误提示样式，覆盖已审查需求：{digest}",
                "requirement_ids": [],
                "interfaces": [{
                    "name": "pageStyles",
                    "operation": "为页面结构与状态标记提供样式",
                    "caller": "浏览器",
                    "parameters": [{"name": "request", "type": "dict",
                                    "description": "页面状态选择器"}],
                    "returns": {"type": "str", "description": "CSS 样式表"},
                    "errors": [{"condition": "样式资源缺失", "message": "回退基础样式"}],
                    "requirement_ids": [], "acceptance_ids": [],
                }],
                "write_paths": css_paths,
                "calls": ["web_page"],
            })
        startup = deliverables.get("startup") if isinstance(deliverables.get("startup"), dict) else {}
        startup = dict(startup)
        entry_owner = (next((m["module_key"] for m in modules
                             if any(path in (m.get("write_paths") or [])
                                    for path in [entry_path, *page_paths])), "")
                       or (modules[0]["module_key"] if modules else ""))
        startup.setdefault("entry_module", entry_owner)
        if not static:
            startup.setdefault("backend_module", "web_backend")
            startup.setdefault("connection", f"{entry_path or 'entry'} 启动服务并转发 /api/* 到 handle_request")
        deliverables["startup"] = startup
        if entry_path and not any(entry_path in (m.get("write_paths") or []) for m in modules):
            target = next((m for m in modules if m.get("module_key") == entry_owner), None)
            if target is not None:
                target.setdefault("write_paths", []).append(entry_path)
            elif modules:
                modules[0].setdefault("write_paths", []).append(entry_path)
    elif entry_path and modules:
        explicit_paths = [path for module in modules for path in (module.get("write_paths") or [])]
        if explicit_paths and entry_path not in explicit_paths and app_type != "web":
            entry_path = explicit_paths[0]
            deliverables["entry"] = entry_path
            for row in deliverables.get("required") or []:
                if isinstance(row, dict) and row.get("kind") == "entry":
                    row["path"] = entry_path
        if entry_path and not any(entry_path in (m.get("write_paths") or []) for m in modules):
            modules[0].setdefault("write_paths", []).append(entry_path)
    for row in deliverables.get("required") or []:
        if not isinstance(row, dict):
            continue
        path = str(row.get("path") or "")
        if not path:
            continue
        if not any(path in (m.get("write_paths") or []) or
                   any(str(w).endswith("/") and path.startswith(str(w))
                       for w in (m.get("write_paths") or []))
                   for m in modules):
            if modules:
                modules[0].setdefault("write_paths", []).append(path)
    return {
        "source": "offline_mock",
        "modules": modules,
        "shared_resources": [],
        "deliverables": deliverables,
        "design_gaps": [],
    }


def _match_feature(text: str) -> dict[str, Any] | None:
    for feature in PLAYBOOK:
        if any(key in text for key in feature["keys"]):
            return feature
    return None


def _requirement_decision(group: str, item: dict[str, Any], index: int) -> dict[str, Any]:
    feature = _match_feature(item["text"])
    if feature:
        choice, cost, satisfies, reason = feature[group.lower()]
    else:
        template = GENERIC[group.lower()]
        choice = template[0].format(text=item["text"])
        cost, satisfies, reason = template[1], template[2], template[3]

    risk = feature[f"risk_{group.lower()}"] if feature else (
        "范围压得过紧可能漏掉必要细节" if group == "A" else "体验项投入过多会挤压交付时间")
    return {
        "id": f"{group}-DEC-{index:02d}",
        "requirement_ids": [item["id"]],
        "scope": item["text"],
        "choice": choice,
        "reason": reason,
        "cost_days": float(cost),
        "satisfies": satisfies,
        "risk": risk,
    }


def _packages(profile: GroupProfile, decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    packages = [{
        "name": f"实现 {decision['requirement_ids'][0]}",
        "optimistic": round(decision["cost_days"] * 0.8, 1),
        "likely": decision["cost_days"],
        "pessimistic": round(decision["cost_days"] * 1.6, 1),
    } for decision in decisions]
    packages.append({
        "name": "联调、验收与演示准备",
        "optimistic": profile.overhead[0],
        "likely": profile.overhead[1],
        "pessimistic": profile.overhead[2],
    })
    return packages


def _claims(group: str, decisions: list[dict[str, Any]],
            constraints: list[dict[str, Any]], estimate: dict[str, Any]) -> list[dict[str, Any]]:
    first_refs = [decision["requirement_ids"][0] for decision in decisions[:2]]
    focus_refs = [decision["requirement_ids"][0] for decision in decisions
                  if any(key in decision["scope"] for key in ("搜索", "收藏"))]
    payment = next((decision for decision in decisions
                    if any(key in decision["scope"] for key in ("支付", "付款"))), None)
    declined = [decision for decision in decisions if decision["satisfies"] == "declined"]

    if group == "A":
        first = ("先跑通发布与搜索，才能在期限内拿到真实反馈", first_refs, "rule")
        second = ((f"「{declined[0]['scope']}」在首版降级为线下流程，避开资质与资金安全",
                   declined[0]["requirement_ids"], "value") if declined else
                  ("把体验项留到后续版本，先保证主流程可用", [], "value"))
    else:
        first = (("完整的搜索与收藏体验决定学生是否愿意再次使用",
                  focus_refs or first_refs, "assumption"))
        second = ((f"「{payment['scope']}」用站内支付与担保交易提升成交率",
                   payment["requirement_ids"], "assumption") if payment else
                  ("更完整的体验能带来更高的回访率", focus_refs[:1], "assumption"))

    days = deadline_days(constraints[0]["text"]) if constraints else None
    if days:
        if estimate["commit_days"] > days:
            third_text = (f"当前范围承诺 {estimate['commit_days']} 天，"
                          f"超出 {days} 天期限，需要放宽或裁剪")
        else:
            third_text = (f"当前范围承诺 {estimate['commit_days']} 天，"
                          f"在 {days} 天期限内")
    else:
        third_text = f"当前范围承诺 {estimate['commit_days']} 天"
    third: tuple[str, list[str], str] = (third_text, [], "rule")

    claims = []
    for index, (text, refs, evidence) in enumerate((first, second, third), 1):
        claim: dict[str, Any] = {"id": f"{group}-{index:02d}", "text": text,
                                 "evidence": evidence}
        if refs:
            claim["requirement_ids"] = refs
        if index == 3 and constraints:
            claim["constraint_ids"] = [constraints[0]["id"]]
        claims.append(claim)
    return claims


def _constraint_checks(decisions: list[dict[str, Any]], constraints: list[dict[str, Any]],
                       estimate: dict[str, Any]) -> list[dict[str, Any]]:
    checks = []
    for item in constraints:
        text = item["text"]
        note, complies = "按约束执行", True
        days = deadline_days(text)
        if days:
            if estimate["commit_days"] > days:
                complies = False
                note = f"承诺 {estimate['commit_days']} 天，超出 {days} 天期限"
            else:
                note = f"承诺 {estimate['commit_days']} 天，在 {days} 天期限内"
        people = headcount(text)
        if people:
            note = f"{people} 人按串行排期，关键路径不并行"
        subjects = forbidden_subjects(text)
        if subjects:
            hit = None
            for decision in decisions:
                if decision["satisfies"] == "declined":
                    continue
                verdict = assess_constraint(text, decision["choice"])
                if verdict["status"] == "conflict":
                    hit = verdict["subject"]
                    break
            if hit:
                complies = False
                note = f"方案包含被约束排除的内容：{hit}"
        checks.append({"constraint_id": item["id"], "note": note, "complies": complies})
    return checks


@dataclass
class Draft:
    draft_id: str
    group: str
    group_name: str
    objective: str
    snapshot_id: str
    snapshot_version: int
    snapshot_hash: str
    summary: str
    decisions: list[dict[str, Any]]
    claims: list[dict[str, Any]]
    assumptions: list[dict[str, Any]]
    risks: list[str]
    constraints_checked: list[dict[str, Any]]
    packages: list[dict[str, Any]]
    estimate: dict[str, Any]
    created_at: str = field(default_factory=now_iso)
    attempt: int = 1
    design: dict[str, Any] = field(default_factory=dict)
    features_fingerprint: str = ""
    protocol_version: str = DESIGN_PROTOCOL_VERSION
    derived_from: dict[str, Any] = field(default_factory=dict)

    @property
    def hash(self) -> str:
        return content_hash(self._content())

    def _content(self) -> dict[str, Any]:
        content = {"group": self.group, "snapshot": [self.snapshot_id, self.snapshot_version,
                                                     self.snapshot_hash],
                   "decisions": self.decisions, "claims": self.claims,
                   "assumptions": self.assumptions, "risks": self.risks,
                   "packages": self.packages}
        if self.design:
            content["design"] = self.design
        if self.features_fingerprint:
            content["features_fingerprint"] = self.features_fingerprint
        if self.protocol_version and self.protocol_version != "legacy":
            content["protocol_version"] = self.protocol_version
        if self.derived_from:
            content["derived_from"] = self.derived_from
        return content

    @property
    def commit_days(self) -> float:
        return float(self.estimate["commit_days"])

    @property
    def declined(self) -> list[str]:
        return [decision["requirement_ids"][0] for decision in self.decisions
                if decision["satisfies"] == "declined"]

    def decision_for(self, requirement_id: str) -> dict[str, Any] | None:
        for decision in self.decisions:
            if requirement_id in decision["requirement_ids"]:
                return decision
        return None

    def to_json(self) -> dict[str, Any]:
        payload = {
            "draft_id": self.draft_id,
            "group": self.group,
            "group_name": self.group_name,
            "objective": self.objective,
            "snapshot_ref": {"snapshot_id": self.snapshot_id, "version": self.snapshot_version,
                             "hash": self.snapshot_hash},
            "summary": self.summary,
            "hash": self.hash,
            "created_at": self.created_at,
            "attempt": self.attempt,
            "decisions": self.decisions,
            "claims": self.claims,
            "assumptions": self.assumptions,
            "risks": self.risks,
            "constraints_checked": self.constraints_checked,
            "packages": self.packages,
            "estimate": self.estimate,
            "declined_requirements": self.declined,
            "features_fingerprint": self.features_fingerprint,
            "protocol_version": self.protocol_version,
        }
        if self.design:
            payload["design"] = deepcopy(self.design)
        if self.derived_from:
            payload["derived_from"] = deepcopy(self.derived_from)
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Draft":
        try:
            draft = cls(
                draft_id=payload["draft_id"],
                group=payload["group"],
                group_name=payload.get("group_name", payload["group"]),
                objective=payload.get("objective", ""),
                snapshot_id=payload["snapshot_ref"]["snapshot_id"],
                snapshot_version=int(payload["snapshot_ref"]["version"]),
                snapshot_hash=payload["snapshot_ref"]["hash"],
                summary=payload.get("summary", ""),
                decisions=payload["decisions"],
                claims=payload["claims"],
                assumptions=payload.get("assumptions", []),
                risks=payload.get("risks", []),
                constraints_checked=payload.get("constraints_checked", []),
                packages=payload.get("packages", []),
                estimate=payload["estimate"],
                created_at=payload.get("created_at", now_iso()),
                attempt=int(payload.get("attempt", 1)),
                design=normalize_design(payload),
                features_fingerprint=str(payload.get("features_fingerprint") or ""),
                protocol_version=str(payload.get("protocol_version") or "legacy"),
                derived_from=deepcopy(payload.get("derived_from") or {}),
            )
        except KeyError as error:
            raise ContractError("INVALID_DRAFT", f"草案缺少字段 {error}", "draft") from None
        if payload.get("hash") and payload["hash"] != draft.hash:
            raise ContractError("HASH_MISMATCH", "草案内容与记录的哈希不一致", "hash")
        return draft



def _group_role(profile: GroupProfile) -> Role:
    return Role(id=f"group-{profile.id}", name=profile.name, focus=profile.objective,
                must_answer=("每条明确要求给出本组选择", "与约束冲突必须写明",
                             "给出模块边界、接口契约、共享资源维护与访问、真实依赖和实际交付路径"),
                forbidden="不得引用快照之外的条目编号；不得用 handleNN 占位接口或无依据的 str→str 契约冒充设计")


def _decisions_from_agent(group: str, raw: dict[str, Any],
                          items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    scope_of = {item["id"]: item["text"] for item in items}
    rows = raw.get("decisions") or []
    if not isinstance(rows, list) or not rows:
        raise ContractError("EMPTY_DRAFT", "模型草案没有 decisions", "decisions")
    decisions = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ContractError("INVALID_FIELD", "决策必须是对象", f"decisions[{index}]")
        refs = [str(item) for item in (row.get("requirement_ids") or [])]
        if not refs:
            raise ContractError("EMPTY_REF", "决策必须引用需求编号",
                                f"decisions[{index}].requirement_ids")
        decisions.append({
            "id": f"{group}-DEC-{index:02d}",
            "requirement_ids": refs,
            "scope": scope_of.get(refs[0], str(row.get("scope") or "")),
            "choice": str(row.get("choice") or "").strip(),
            "reason": str(row.get("reason") or "").strip(),
            "cost_days": float(row.get("cost_days") or 0),
            "satisfies": row.get("satisfies") or "full",
            "risk": str(row.get("risk") or "").strip(),
        })
    return decisions


def _claims_from_agent(group: str, raw: dict[str, Any]) -> list[dict[str, Any]]:
    rows = raw.get("claims") or []
    claims = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not str(row.get("text") or "").strip():
            continue
        claim = {"id": f"{group}-{index:02d}", "text": str(row["text"]).strip(),
                 "evidence": row.get("evidence") if row.get("evidence") in
                 ("fact", "rule", "value", "assumption") else "rule"}
        refs = [str(item) for item in (row.get("requirement_ids") or [])]
        constraints = [str(item) for item in (row.get("constraint_ids") or [])]
        if refs:
            claim["requirement_ids"] = refs
        if constraints:
            claim["constraint_ids"] = constraints
        claims.append(claim)
    return claims

def _draft_features_fingerprint(features: dict[str, Any] | None) -> str:
    if not isinstance(features, dict):
        return ""
    from .features import features_fingerprint

    return features_fingerprint(features)


def design_contract_problems(draft: Draft, snapshot: Snapshot) -> list[dict[str, Any]]:
    """返回草案工程设计的阻断问题；供草案阶段补齐、评审资格与最终审计共用。"""
    if not isinstance(draft.design, dict) or not draft.design:
        return [{
            "id": f"DIS-{draft.group}-01",
            "draft": draft.draft_id,
            "severity": "blocking",
            "scope": "design",
            "design_issue": True,
            "type": "DESIGN_CONTRACT_MISSING",
            "requirement_ids": [],
            "issue": "草案没有给出工程边界设计（模块职责、接口、共享资源、交付路径）",
        }]
    from .spec import design_problems

    issues, _trial = design_problems(
        snapshot, draft.design, decisions=draft.decisions, base=draft)
    rows = []
    for index, item in enumerate(issues, 1):
        if item.get("severity") != "blocking":
            continue
        row = {
            "id": f"DIS-{draft.group}-{index:02d}",
            "draft": draft.draft_id,
            "severity": "blocking",
            "scope": item.get("scope") or "design",
            "design_issue": True,
            "type": item.get("type") or item.get("code") or "DESIGN_CONTRACT_INCOMPLETE",
            "requirement_ids": list(item.get("requirement_ids") or []),
            "module_ids": list(item.get("module_ids") or []),
            "issue": str(item.get("issue") or item.get("message") or ""),
        }
        for key in ("target", "target_module", "target_modules", "required_interface",
                    "existing_pages", "required_detail", "evidence", "fix_hint",
                    "allowed_resolutions", "cycle", "cycle_edges", "via_resources"):
            if item.get(key) not in (None, "", [], {}):
                row[key] = deepcopy(item[key])
        rows.append(row)
    return rows


def _repair_draft_design(draft: Draft, snapshot: Snapshot, agent: Any,
                         view: dict[str, Any], group: str,
                         features: dict[str, Any] | None) -> None:
    """草案阶段定向补齐设计；局部补丁按允许路径应用，验证通过才提交。"""
    from .agents import CLI_NON_RETRYABLE_ERRORS
    from .contracts import error_failure_category

    issues = design_contract_problems(draft, snapshot)
    if not issues:
        return
    allowed_paths = ["design.modules", "design.modules.depends_on",
                     "design.modules.calls", "design.modules.interfaces",
                     "design.deliverables.pages", "design.deliverables.startup",
                     "design.shared_resources", "design.design_gaps"]
    role = _group_role(GROUPS[group])
    errors: list[dict[str, Any]] = []
    last_format_error = ""
    working_design = deepcopy(draft.design)
    working_issues = deepcopy(issues)
    working_hash = content_hash(working_design)
    reference_ids = {
        "requirement_ids": [str(row["id"]) for row in snapshot.requirements],
        "constraint_refs": [str(row["id"]) for row in snapshot.constraints],
    }
    snapshot_ref = {"snapshot_id": snapshot.snapshot_id, "version": snapshot.version,
                    "hash": snapshot.hash}
    for attempt in range(1, MAX_DESIGN_REPAIRS + 1):
        try:
            catalog = (working_design.get("reference_catalog")
                       if isinstance(working_design, dict) else None)
            if not isinstance(catalog, dict):
                catalog = design_reference_catalog(working_design or {})
        except ContractError:
            catalog = {"modules": [], "module_keys": []}
        repair_context = deepcopy(view)
        repair_context["draft_task"] = "design_repair"
        repair_context["_retry_owner"] = "pipeline"
        repair_context["design_repair"] = {
            "attempt": attempt,
            "max_attempts": MAX_DESIGN_REPAIRS,
            "tasks": deepcopy(working_issues),
            "previous_design": deepcopy(working_design),
            "previous_design_hash": working_hash,
            "reference_catalog": deepcopy(catalog),
            "reference_ids": deepcopy(reference_ids),
            "decisions": deepcopy(draft.decisions),
            "estimate": deepcopy(draft.estimate),
            "format_error": last_format_error,
            "allowed_paths": allowed_paths,
            "instruction": (
                "只补齐或修正 design，不要改写 decisions、claims、packages 或 estimate。"
                "局部修改请返回 design_patch 对象（只包含要改的字段），"
                "modules 项必须按 reference_catalog 的 module_key 精确指定，"
                "shared_resources 项必须按 id 精确指定，省略字段会保留原值。"
                "只有确实需要完整替换时，才返回 replace_design=true 与完整 design "
                "并保持模块集合完整；新增/删除/改名必须用 add_modules/remove_modules/rename_modules 显式声明。"
                "无参接口必须显式写 parameters: []；requirement_ids 只放真实 R 编号，"
                "约束放 constraint_refs；共享接口引用使用 reference_catalog 的 module_key + interface_id。"
                "只返回本任务补丁，禁止按名称相似或子串猜测模块。不得用 handleNN(str)->str 占位接口或无依据契约冒充设计。"
                "若 tasks 包含 DESIGN_CAPABILITY_GAP，必须使用 target_module(s) 指定的现有模块，"
                "并按 required_interface 补全或修正 handle_request 接口。"
                "若 tasks 包含 MULTIPAGE_NOT_DESIGNED，必须使用 existing_pages 中的页面 ID/路由。"
                "若 tasks 指出依赖环，不得仅删除依赖边或清空 consumers 放行。"
            ),
        }
        try:
            raw = agent.respond("draft", role, repair_context)
        except ContractError as error:
            category = error_failure_category(error)
            if category == "provider" or error.code in CLI_NON_RETRYABLE_ERRORS:
                error.with_context(detail={
                    "stage": "design_pending",
                    "draft_id": draft.draft_id,
                    "design_repair_tasks": deepcopy(working_issues),
                    "attempts": errors,
                    "failure_class": category,
                    "working_candidate": {
                        "design": deepcopy(working_design), "hash": working_hash,
                        "problems": deepcopy(working_issues), "snapshot_ref": snapshot_ref,
                    },
                    "preserved": {
                        "draft": draft.to_json(),
                        "decisions": deepcopy(draft.decisions),
                        "claims": deepcopy(draft.claims),
                        "packages": deepcopy(draft.packages),
                        "estimate": deepcopy(draft.estimate),
                        "design": deepcopy(draft.design),
                    },
                })
                raise
            last_format_error = f"{error.code}: {error.message}"
            errors.append({
                "attempt": attempt,
                "kind": "format_error" if category == "format" else "repair_error",
                "failure_class": category,
                "code": error.code, "message": error.message,
                "raw_output": deepcopy(getattr(error, "raw_output", None)),
            })
            continue
        if not isinstance(raw, dict):
            last_format_error = "design 补齐输出必须是 JSON 对象"
            errors.append({"attempt": attempt, "kind": "format_error",
                           "failure_class": "format", "code": "INVALID_OUTPUT",
                           "message": last_format_error, "candidate": deepcopy(raw)})
            continue
        try:
            mode, candidate_design = apply_design_response(
                working_design, raw, allowed_paths=allowed_paths)
        except ContractError as error:
            category = error_failure_category(error)
            if category == "provider":
                raise
            last_format_error = f"{error.code}: {error.message}"
            errors.append({
                "attempt": attempt, "kind": "invalid_patch",
                "failure_class": category, "code": error.code,
                "message": error.message, "candidate": deepcopy(raw),
                "mode": "patch" if isinstance(raw.get("design_patch") or raw.get("patch"), dict)
                else "replace",
            })
            continue
        candidate = deepcopy(draft)
        candidate.design = candidate_design
        candidate_issues = design_contract_problems(candidate, snapshot)
        candidate_hash = content_hash(candidate_design)
        if not candidate_issues:
            draft.design = candidate_design
            return
        last_format_error = ""
        errors.append({
            "attempt": attempt, "kind": "design_incomplete",
            "failure_class": "design", "mode": mode,
            "tasks": [str(row.get("issue") or "") for row in candidate_issues],
            "candidate": deepcopy(candidate_design),
            "candidate_hash": candidate_hash,
            "snapshot_ref": snapshot_ref,
        })
        working_design = candidate_design
        working_issues = candidate_issues
        working_hash = candidate_hash
    rejected = [row for row in errors if row.get("candidate") is not None]
    raise ContractError(
        "DRAFT_DESIGN_INCOMPLETE",
        "草案设计在有限补齐预算内仍未满足工程交接要求："
        + "；".join(str(row.get("issue") or "") for row in working_issues[:4]),
        "design",
        detail={
            "stage": "design_pending",
            "draft_id": draft.draft_id,
            "design_repair_tasks": deepcopy(working_issues),
            "attempts": errors,
            "rejected_candidates": deepcopy(rejected),
            "working_candidate": {
                "design": deepcopy(working_design), "hash": working_hash,
                "problems": deepcopy(working_issues), "snapshot_ref": snapshot_ref,
            },
            "preserved": {
                "draft": draft.to_json(),
                "decisions": deepcopy(draft.decisions),
                "claims": deepcopy(draft.claims),
                "packages": deepcopy(draft.packages),
                "estimate": deepcopy(draft.estimate),
                "design": deepcopy(draft.design),
            },
            "recoverable": True,
        },
    )


def _draft_work_dir(directory: str | Path | None, group: str) -> Path | None:
    if directory is None:
        return None
    return Path(directory) / "draft_work" / f"DRAFT-{group}"


def _batch_source(snapshot: Snapshot, features: dict[str, Any] | None, group: str) -> dict[str, Any]:
    return {
        "snapshot_id": snapshot.snapshot_id, "snapshot_version": snapshot.version,
        "snapshot_hash": snapshot.hash, "features_fingerprint": _draft_features_fingerprint(features),
        "group": group, "protocol_version": DESIGN_PROTOCOL_VERSION,
    }


def _stage_record(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = read_json(path)
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _save_stage(path: Path | None, payload: dict[str, Any]) -> None:
    if path is not None:
        write_json(path, payload)


def _parse_position(message: str) -> dict[str, Any]:
    match = re.search(r"line\s+(\d+)\s+column\s+(\d+)", str(message or ""))
    if not match:
        return {}
    return {"line": int(match.group(1)), "column": int(match.group(2))}


def _draft_design_in_modules(snapshot: Snapshot, agent: Any, role: Any,
                             view: dict[str, Any], notify: Any | None = None, *,
                             directory: str | Path | None = None,
                             features: dict[str, Any] | None = None,
                             group: str | None = None) -> dict[str, Any]:
    from .contracts import error_failure_category

    note = notify or (lambda _message: None)
    group_id = str(group or role.id)
    work = _draft_work_dir(directory, group_id)
    source = _batch_source(snapshot, features, group_id)

    def load_done(name: str) -> dict[str, Any] | None:
        record = _stage_record(work / name if work is not None else None)
        if record and record.get("status") == "done" and record.get("source") == source:
            return record
        return None

    plan_record = load_done("plan.json")
    if plan_record is not None and isinstance(plan_record.get("output"), dict):
        raw = deepcopy(plan_record["output"])
        note(f"复用 {role.id} 决策计划检查点")
    else:
        plan_ctx = deepcopy(view)
        plan_ctx["draft_task"] = "draft_plan"
        plan_ctx["_retry_owner"] = "pipeline"
        note(f"生成 {role.id} 决策计划")
        raw = agent.respond("draft", role, plan_ctx)
        raw = deepcopy(raw) if isinstance(raw, dict) else {}
        _save_stage(work / "plan.json" if work is not None else None, {
            "stage": "draft_plan", "source": source, "status": "done",
            "output": deepcopy(raw), "saved_at": now_iso()})

    skeleton_record = load_done("skeleton.json")
    if skeleton_record is not None and isinstance(skeleton_record.get("design"), dict):
        design = deepcopy(skeleton_record["design"])
        note(f"复用 {role.id} 设计骨架检查点")
    else:
        skeleton_ctx = deepcopy(view)
        skeleton_ctx["draft_task"] = "design_skeleton"
        skeleton_ctx["_retry_owner"] = "pipeline"
        note(f"生成 {role.id} 设计骨架")
        skeleton = agent.respond("draft", role, skeleton_ctx)
        design = normalize_design(skeleton)
        if not design:
            raise ContractError("INVALID_FIELD", "模块化设计骨架缺少 design 对象", "design")
    design["reference_catalog"] = design_reference_catalog(design)
    catalog = deepcopy(design["reference_catalog"])
    _save_stage(work / "skeleton.json" if work is not None else None, {
        "stage": "design_skeleton", "source": source, "status": "done",
        "output": deepcopy(design), "design": deepcopy(design), "catalog": catalog,
        "saved_at": now_iso()})
    _save_stage(work / "catalog.json" if work is not None else None, {
        "stage": "design_catalog", "source": source, "status": "done",
        "catalog": deepcopy(catalog), "saved_at": now_iso()})

    modules = design.get("modules") if isinstance(design.get("modules"), list) else []
    catalog_keys = {str(row.get("module_key") or "").casefold()
                    for row in catalog.get("modules") or [] if isinstance(row, dict)}
    batch_size = 2
    for start in range(0, len(modules), batch_size):
        batch = modules[start:start + batch_size]
        batch_index = start // batch_size + 1
        batch_file = work / "batches" / f"batch-{batch_index:02d}.json" if work is not None else None
        target_keys = [str(row.get("module_key") or row.get("name") or "").strip() for row in batch]
        done = load_done(f"batches/batch-{batch_index:02d}.json")
        if done is not None and done.get("module_keys") == target_keys and isinstance(done.get("modules"), dict):
            by_key = {str(key).casefold(): deepcopy(value)
                      for key, value in done["modules"].items()}
            for target in batch:
                key = str(target.get("module_key") or target.get("name") or "").strip()
                detail = by_key.get(key.casefold()) or {}
                for field, value in detail.items():
                    if field != "module_key" and value not in (None, [], ""):
                        target[field] = deepcopy(value)
            note(f"复用 {role.id} 模块接口批次 {batch_index} 检查点")
            continue

        batch_ctx_base = deepcopy(view)
        batch_ctx_base["draft_task"] = "design_module_batch"
        batch_ctx_base["_retry_owner"] = "pipeline"
        batch_ctx_base["design_module_targets"] = deepcopy(batch)
        batch_ctx_base["reference_catalog"] = deepcopy(catalog)
        batch_names = "、".join(target_keys)
        failures: list[dict[str, Any]] = []
        raw_result: Any = None
        detail_by_key: dict[str, dict[str, Any]] = {}
        parsed_ok = False
        for attempt in range(1, 3):
            batch_ctx = deepcopy(batch_ctx_base)
            if failures:
                batch_ctx["format_error"] = deepcopy(failures[-1])
                batch_ctx["previous_raw_output"] = raw_result
            note(f"生成 {role.id} 模块接口批次 {batch_index}：{batch_names}"
                 + (f"（格式恢复第 {attempt} 次）" if attempt > 1 else ""))
            try:
                result = agent.respond("draft", role, batch_ctx)
            except ContractError as error:
                category = error_failure_category(error)
                raw_result = getattr(error, "raw_output", raw_result)
                if category == "provider":
                    raise
                failures.append({
                    "attempt": attempt, "code": error.code, "message": error.message,
                    "failure_class": category, "path": error.path,
                    "position": _parse_position(error.message),
                    "raw_output": deepcopy(raw_result),
                })
                continue
            raw_result = result
            rows = (result or {}).get("modules") if isinstance(result, dict) else None
            if not isinstance(rows, list):
                failures.append({
                    "attempt": attempt, "code": "INVALID_FIELD",
                    "message": "模块接口补齐输出缺少 modules", "failure_class": "format",
                    "path": "modules", "raw_output": deepcopy(raw_result)})
                continue
            unknown = []
            row_by_key: dict[str, dict[str, Any]] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = str(row.get("module_key") or "").strip()
                if not key or key.casefold() not in {k.casefold() for k in target_keys} or key.casefold() not in catalog_keys:
                    unknown.append(key or "（缺少 module_key）")
                    continue
                row_by_key[key.casefold()] = row
            missing = [key for key in target_keys if key.casefold() not in row_by_key]
            if unknown or missing:
                failures.append({
                    "attempt": attempt, "code": "UNKNOWN_MODULE_REF" if unknown else "INVALID_FIELD",
                    "message": ("模块接口批次返回目录外模块：" + "、".join(unknown))
                    if unknown else ("模块接口批次缺少模块：" + "、".join(missing)),
                    "failure_class": "design" if unknown else "format",
                    "raw_output": deepcopy(raw_result)})
                continue
            detail_by_key = row_by_key
            parsed_ok = True
            break
        if not parsed_ok:
            if work is not None:
                _save_stage(batch_file, {
                    "stage": "design_module_batch", "batch": batch_index,
                    "module_keys": target_keys, "source": source, "status": "failed",
                    "raw_output": deepcopy(raw_result), "attempts": deepcopy(failures),
                    "saved_at": now_iso()})
            last = failures[-1] if failures else {}
            raise ContractError(
                str(last.get("code") or "INVALID_OUTPUT"),
                f"模块接口批次 {batch_index} 解析失败：" + str(last.get("message") or ""),
                str(last.get("path") or "modules"),
                detail={
                    "stage": "module_batch", "group": role.id, "batch": batch_index,
                    "module_keys": target_keys, "failure_class": last.get("failure_class"),
                    "parse_position": last.get("position") or {},
                    "raw_output": deepcopy(raw_result),
                    "attempts": deepcopy(failures),
                    "preserved_batches": list(range(1, batch_index)),
                })
        for target in batch:
            key = str(target.get("module_key") or target.get("name") or "").strip()
            detail = detail_by_key.get(key.casefold()) or {}
            for field in ("interfaces", "responsibility", "write_paths", "calls",
                          "depends_on", "kind", "necessity", "source"):
                if field in detail and detail.get(field) not in (None, [], ""):
                    target[field] = deepcopy(detail[field])
        modules_after = design_reference_catalog(design)
        design["reference_catalog"] = modules_after
        catalog = deepcopy(modules_after)
        _save_stage(work / "catalog.json" if work is not None else None, {
            "stage": "design_catalog", "source": source, "status": "done",
            "catalog": deepcopy(catalog), "saved_at": now_iso()})
        _save_stage(batch_file, {
            "stage": "design_module_batch", "batch": batch_index,
            "module_keys": target_keys, "source": source, "status": "done",
            "output": deepcopy(raw_result), "modules": {
                str(row.get("module_key") or row.get("name")): deepcopy(row)
                for row in detail_by_key.values()},
            "attempts": deepcopy(failures), "saved_at": now_iso()})
    design["reference_catalog"] = design_reference_catalog(design)
    raw["design"] = design
    return raw


def build_draft(snapshot: Snapshot, group: str, *, attempt: int = 1,
                context: dict[str, Any] | None = None,
                agent: Any | None = None,
                features: dict[str, Any] | None = None,
                notify: Any | None = None,
                directory: str | Path | None = None) -> Draft:
    if group not in GROUPS:
        raise ContractError("UNKNOWN_GROUP", f"未知方案组 {group}", "group")
    profile = GROUPS[group]
    view = (deepcopy(context) if context is not None
            else group_context(snapshot, profile, features=features))
    items = view["snapshot"]["items"]
    requirements = [item for item in items if item["type"] == "requirement"]
    constraints = [item for item in items if item["type"] == "constraint"]
    if not requirements:
        raise ContractError("NO_REQUIREMENT", "快照里没有明确要求，无法出方案", "items")

    if agent is not None:
        call_view = deepcopy(view)
        call_view["_retry_owner"] = "pipeline"
        role = _group_role(profile)
        note = notify or (lambda _message: None)
        note(f"生成 {group} 组完整草案")
        try:
            raw = agent.respond("draft", role, call_view)
        except ContractError as error:
            if getattr(error, "truncated", False) or error.code in {
                    "LLM_BAD_JSON", "INVALID_OUTPUT"}:
                note(f"生成 {group} 组整份草案输出被截断，切换按模块生成")
                raw = _draft_design_in_modules(snapshot, agent, role, view, notify=notify,
                                               directory=directory, features=features, group=group)
            else:
                raise
        decisions = _decisions_from_agent(group, raw, requirements)
        packages = _packages(profile, decisions)
        estimate = pert(packages)
        claims = _claims_from_agent(group, raw) or _claims(group, decisions,
                                                           constraints, estimate)
        assumptions = [row for row in (raw.get("assumptions") or [])
                       if isinstance(row, dict) and row.get("text")] or [
            {"text": "模型给出的方案可以在期限内完成", "verify_by": "评审时逐条核对估算"}]
        risks = [str(row).strip() for row in (raw.get("risks") or []) if str(row).strip()]
        risks = risks or [row["risk"] for row in decisions[:2] if row.get("risk")]
        design = normalize_design(raw)
    else:
        decisions = [_requirement_decision(group, item, index)
                     for index, item in enumerate(requirements, 1)]
        packages = _packages(profile, decisions)
        estimate = pert(packages)
        claims = _claims(group, decisions, constraints, estimate)
        assumptions = ([{"text": "学生愿意线下当面交易",
                         "verify_by": "访谈 5 名学生，记录最近一次交易方式"}]
                       if group == "A" else
                       [{"text": "学生愿意为更完整的体验多等一到两周",
                         "verify_by": "对比两版原型的完成率与回访率"}])
        risks = ([d["risk"] for d in decisions[:2]] +
                 (["线下交易缺少凭证，纠纷处理成本高"] if draft_declined(decisions) else []))
        design = _offline_design(snapshot, decisions, features)

    checks = _constraint_checks(decisions, constraints, estimate)

    draft = Draft(
        draft_id=f"DRAFT-{group}",
        group=group,
        group_name=profile.name,
        objective=profile.objective,
        snapshot_id=snapshot.snapshot_id,
        snapshot_version=snapshot.version,
        snapshot_hash=snapshot.hash,
        summary=(f"{profile.name}：{len(decisions)} 条需求决策，"
                 f"承诺 {estimate['commit_days']} 天"),
        decisions=decisions,
        claims=claims,
        assumptions=assumptions,
        risks=risks,
        constraints_checked=checks,
        packages=packages,
        estimate=estimate,
        attempt=attempt,
        design=design,
        features_fingerprint=_draft_features_fingerprint(features),
        protocol_version=DESIGN_PROTOCOL_VERSION,
    )
    if agent is not None:
        if notify is not None:
            notify(f"校验 {group} 组草案设计")
        _repair_draft_design(draft, snapshot, agent, view, group, features)
    validate_draft(draft, snapshot)
    if notify is not None:
        notify(f"{group} 组草案完成")
    return draft


def draft_declined(decisions: list[dict[str, Any]]) -> bool:
    return any(decision["satisfies"] == "declined" for decision in decisions)


def validate_draft(draft: Draft, snapshot: Snapshot) -> None:
    """草案契约：需求必须全覆盖，所有引用必须能回指快照。"""
    if not draft.claims:
        raise ContractError("EMPTY_DRAFT", "草案没有任何主张", "claims")
    covered = {rid for decision in draft.decisions
               for rid in decision["requirement_ids"]}
    missing = snapshot.ids("requirement") - covered
    if missing:
        raise ContractError("DRAFT_COVERAGE",
                            f"草案遗漏需求：{', '.join(sorted(missing))}", "decisions")

    for index, decision in enumerate(draft.decisions):
        path = f"decisions[{index}]"
        snapshot.ensure_known(decision["requirement_ids"], path=f"{path}.requirement_ids")
        if decision["satisfies"] not in SATISFIES:
            raise ContractError("INVALID_ENUM", "满足程度取值不合法", f"{path}.satisfies")
        if float(decision["cost_days"]) <= 0:
            raise ContractError("INVALID_FIELD", "成本必须大于 0", f"{path}.cost_days")

    for index, claim in enumerate(draft.claims):
        path = f"claims[{index}].requirement_ids"
        snapshot.ensure_known(claim.get("requirement_ids", []), path=path)
        snapshot.ensure_known(claim.get("constraint_ids", []), path=path)
    for index, check in enumerate(draft.constraints_checked):
        snapshot.ensure_known([check["constraint_id"]],
                              path=f"constraints_checked[{index}].constraint_id")
    if not isinstance(draft.design, dict) or not draft.design:
        raise ContractError("DRAFT_DESIGN_MISSING",
                            "新草案必须给出工程边界设计，不能先标成功再交规格检查",
                            "design")
    for index, module in enumerate(draft.design.get("modules") or []):
        if not isinstance(module, dict):
            continue
        if module.get("requirement_ids"):
            snapshot.ensure_known([str(ref) for ref in module.get("requirement_ids") or []],
                                  path=f"design.modules[{index}].requirement_ids")
        for item in module.get("interfaces") or []:
            if isinstance(item, dict) and item.get("requirement_ids"):
                snapshot.ensure_known([str(ref) for ref in item.get("requirement_ids") or []
                                       if str(ref).startswith(("R-", "C-", "Q-"))],
                                      path=f"design.modules[{index}].interfaces.requirement_ids")
    problems = design_contract_problems(draft, snapshot)
    if problems:
        raise ContractError(
            "DRAFT_DESIGN_INCOMPLETE",
            "草案工程设计不完整：" + "；".join(str(row.get("issue") or "")
                                              for row in problems[:4]),
            "design",
            detail={"stage": "design_pending", "draft_id": draft.draft_id,
                    "design_repair_tasks": deepcopy(problems),
                    "recoverable": True},
        )


def run_groups(snapshot: Snapshot, *, groups: Iterable[str] = ("A", "B"),
               on_context: Any | None = None,
               agent: Any | None = None,
               features: dict[str, Any] | None = None) -> dict[str, Draft]:
    """依次生成两组草案；每组使用独立上下文，互不可见。"""
    if snapshot.status != "confirmed":
        raise ContractError("SNAPSHOT_NOT_CONFIRMED",
                            "开始出方案前必须先确认快照", "status")
    drafts: dict[str, Draft] = {}
    for group in groups:
        profile = GROUPS[group]
        context = deepcopy(group_context(snapshot, profile, features=features))
        if on_context is not None:
            on_context(group, context)
        drafts[group] = build_draft(snapshot, group, context=context, agent=agent,
                                    features=features)
    return drafts
