"""规格自审查：需求覆盖、约束冲突、验收条件三类确定性检查。

审查不看模型措辞，只看规格里的结构化字段，因此结论可复现：
- 覆盖：每条需求是否有决策、模块、验收项；
- 冲突：期限是否小于估算、人力是否撑不住并行度、是否包含被禁止的内容；
- 验收：每条验收条件是否可度量（阈值、数量、比例或明确判定方式）。
"""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import Path
from typing import Any

from .constraints import (
    assess_constraint, deadline_days, dependency_limited_subject, forbidden_subjects,
    headcount, introduces_third_party_dependency,
)
from .snapshot import Snapshot, acceptance_merge_key
from .spec import (Spec, _norm_ref, collect_shared_resources, interface_is_placeholder,
                   validate_shared_resource_contracts)
from .storage import content_hash, write_json

TYPE_SEVERITY = {
    "COVERAGE_MISSING_DECISION": "blocking",
    "COVERAGE_MISSING_MODULE": "blocking",
    "COVERAGE_MISSING_ACCEPTANCE": "blocking",
    "REQUIREMENT_OVERRIDDEN": "blocking",
    "DISCUSSION_UNRESOLVED": "blocking",
    "ENGINEERING_TASK_OPEN": "blocking",
    "CONSTRAINT_CONFLICT": "blocking",
    # 关键词匹配只产生待复核候选，不直接阻断发布。
    "CONSTRAINT_VIOLATION": "major",
    "CONSTRAINT_UNCERTAIN": "major",
    "CONSTRAINT_RISK": "major",
    "CONSTRAINT_UNVERIFIED": "major",
    "ACCEPTANCE_NOT_MEASURABLE": "blocking",
    "ACCEPTANCE_SOURCE_INVALID": "blocking",
    "ACCEPTANCE_CONFLICT": "blocking",
    "MAPPING_INCONSISTENT": "major",
    "NON_GOAL_OVERLAP": "major",
    "DECISION_NO_REASON": "blocking",
    "DECISION_NO_SOURCE": "blocking",
    "INTERFACE_INCOMPLETE": "major",
    "INTERFACE_PLACEHOLDER": "blocking",
    "INTERFACE_CONTRACT_INCOMPLETE": "blocking",
    "DESIGN_CONTRACT_MISSING": "blocking",
    "DESIGN_GAP_UNRESOLVED": "blocking",
    "DELIVERABLE_PATH_MISSING": "blocking",
    "DELIVERABLE_UNMAPPED": "blocking",
    "DELIVERABLE_OWNER_MISSING": "blocking",
    "DELIVERABLE_PATH_MISMATCH": "blocking",
    "DELIVERABLE_ENTRY_MISMATCH": "blocking",
    "DELIVERABLE_RUNTIME_MECHANISM_MISSING": "blocking",
    "MODULE_DEPENDENCY_MISSING": "blocking",
    "ESTIMATE_MISSING": "major",
    "MODULE_OVERLAP": "major",
    "MODULE_UNTRACED": "blocking",
    "MODULE_DEPENDENCY_INVALID": "blocking",
    "SUPPORT_MODULE_INCOMPLETE": "blocking",
    "ACCEPTANCE_DUPLICATE": "major",
    "SHARED_RESOURCE_CONFLICT": "blocking",
    "SHARED_RESOURCE_CONTRACT_CONFLICT": "blocking",
    "SHARED_RESOURCE_OWNER_MISSING": "blocking",
    "SHARED_RESOURCE_INTERFACE_MISSING": "blocking",
    "SHARED_RESOURCE_INTERFACE_INVALID": "blocking",
    "SHARED_RESOURCE_CONTRACT_MISSING": "blocking",
    "DESIGN_CONVERSION_ERROR": "blocking",
    "DESIGN_REFERENCE_INVALID": "blocking",
    "DESIGN_MODULE_INCOMPLETE": "blocking",
    "MULTIPAGE_NOT_DESIGNED": "blocking",
    "DESIGN_CAPABILITY_GAP": "blocking",
    "REQUIREMENT_DESIGN_UNBOUND": "blocking",
    "REQUIREMENT_DETAIL_UNBOUND": "blocking",
    "STARTUP_AUTO_OPEN_MISSING": "blocking",
    "ACCEPTANCE_CONVERSION_FAILED": "blocking",
    "ACCEPTANCE_NEEDS_NORMALIZATION": "blocking",
}
TYPE_LABEL = {
    "COVERAGE_MISSING_DECISION": "需求没有对应决策",
    "COVERAGE_MISSING_MODULE": "需求没有对应模块",
    "COVERAGE_MISSING_ACCEPTANCE": "需求没有验收条件",
    "REQUIREMENT_OVERRIDDEN": "需求被降级或未满足",
    "DISCUSSION_UNRESOLVED": "讨论仍有未解决的阻断",
    "ENGINEERING_TASK_OPEN": "工程风险任务尚未关闭并验证",
    "CONSTRAINT_CONFLICT": "估算与期限冲突",
    "CONSTRAINT_VIOLATION": "方案违反禁止项",
    "CONSTRAINT_UNCERTAIN": "约束与方案关系待定向复核",
    "CONSTRAINT_RISK": "人力与并行度不匹配",
    "CONSTRAINT_UNVERIFIED": "约束没有核对方式",
    "ACCEPTANCE_NOT_MEASURABLE": "验收条件不可判定",
    "ACCEPTANCE_SOURCE_INVALID": "验收来源或编号不一致",
    "ACCEPTANCE_CONFLICT": "验收预期存在冲突",
    "MAPPING_INCONSISTENT": "需求与模块映射不一致",
    "NON_GOAL_OVERLAP": "非目标与方案范围重叠",
    "DECISION_NO_REASON": "决策缺少理由",
    "DECISION_NO_SOURCE": "决策缺少来源",
    "INTERFACE_INCOMPLETE": "接口缺少输入或输出",
    "INTERFACE_PLACEHOLDER": "接口仍是占位契约",
    "INTERFACE_CONTRACT_INCOMPLETE": "接口业务契约不完整",
    "DESIGN_CONTRACT_MISSING": "缺少工程边界设计",
    "DESIGN_GAP_UNRESOLVED": "关键设计缺口未解决",
    "DELIVERABLE_PATH_MISSING": "交付物缺少实际工程路径",
    "DELIVERABLE_UNMAPPED": "交付类别未映射到工程路径",
    "DELIVERABLE_OWNER_MISSING": "交付物缺少产出模块",
    "DELIVERABLE_PATH_MISMATCH": "交付路径与模块写路径不一致",
    "DELIVERABLE_ENTRY_MISMATCH": "启动入口与后端调用关系未说明",
    "DELIVERABLE_RUNTIME_MECHANISM_MISSING": "运行时文件缺少创建机制",
    "MODULE_DEPENDENCY_MISSING": "模块缺少真实依赖",
    "ESTIMATE_MISSING": "模块缺少估算",
    "MODULE_OVERLAP": "模块职责可能重叠",
    "MODULE_UNTRACED": "业务模块未追溯到明确需求",
    "MODULE_DEPENDENCY_INVALID": "模块依赖无效",
    "SUPPORT_MODULE_INCOMPLETE": "技术支撑模块说明不完整",
    "ACCEPTANCE_DUPLICATE": "存在重复验收条目",
    "SHARED_RESOURCE_CONFLICT": "共享资源维护方冲突",
    "SHARED_RESOURCE_CONTRACT_CONFLICT": "共享资源契约不一致",
    "SHARED_RESOURCE_OWNER_MISSING": "共享资源缺少维护方",
    "SHARED_RESOURCE_INTERFACE_MISSING": "共享资源缺少访问接口",
    "SHARED_RESOURCE_INTERFACE_INVALID": "共享资源接口引用无效",
    "SHARED_RESOURCE_CONTRACT_MISSING": "共享资源缺少完整契约定义",
    "DESIGN_CONVERSION_ERROR": "设计转换失败",
    "DESIGN_REFERENCE_INVALID": "设计引用无法解析",
    "DESIGN_MODULE_INCOMPLETE": "设计模块说明不完整",
    "MULTIPAGE_NOT_DESIGNED": "多页面要求未落实为页面设计",
    "DESIGN_CAPABILITY_GAP": "设计不满足已登记运行能力",
    "REQUIREMENT_DESIGN_UNBOUND": "冻结要求未绑定到设计或验收",
    "REQUIREMENT_DETAIL_UNBOUND": "冻结要求的关键细节未落实到设计",
    "STARTUP_AUTO_OPEN_MISSING": "启动后自动打开首页未设计",
    "ACCEPTANCE_CONVERSION_FAILED": "验收文本转换失败",
    "ACCEPTANCE_NEEDS_NORMALIZATION": "验收待定向归一化",
}

MEASURABLE = re.compile(
    r"\d+\s*(?:%|台|步|小时|分钟|天|人|次|条|ms|秒)|[≤≥<>]|通过率|成功率|阈值|100%|"
    r"输入样例|预期输出|逐项一致|断言|测试用例|输入\s*[:：]|预期\s*[:：]")

# 可判定的可观察结果：页面状态、数据变化、错误提示、禁止操作、持久化结果。
# 仅在验收缺少结构化 expected 时作为候选识别；有结构化动作/预期时直接以结构化字段为准。
OBSERVABLE_OUTCOME = re.compile(
    r"显示|展示|出现|呈现|进入|返回|输出|打印|提示|报错|错误|拒绝|阻止|拦截|阻断|"
    r"成功|失败|保存|保留|仍在|不变|更新|新增|移除|删除|增加|减少|清空|恢复|刷新|"
    r"持久化|跳转|重定向|加载|列出|包含|一致|等于|校验|允许|禁止|不可|禁用|可点击|"
    r"可访问|可见|为空|非空|通过|写入|读取|记录|状态|名单|列表|页面|按钮|数据|关闭|开启",
    re.I)

# 只看感受、程度或空泛“预期”，没有可观察结果。
VAGUE_OUTCOME = re.compile(r"尽快|体验|友好|流畅|美观|合理|尽量|适当|优化|完善|达到预期|良好")


def _acceptance_decidability(row: dict[str, Any]) -> tuple[bool, str, str]:
    """判断一条验收是否具备可判定条件：优先结构化字段，关键词只做候选识别。"""
    expected = str(row.get("expected") or "").strip()
    input_text = str(row.get("input") or "").strip()
    action = str(row.get("action") or "").strip()
    criterion = str(row.get("criterion") or "").strip()
    status = str(row.get("parse_status") or "").strip()
    if status == "conversion_failed":
        return False, "conversion_failed", (str(row.get("ambiguity_reason") or "").strip()
                                             or "验收文本转换失败：程序未能拆分动作与预期")
    if status == "needs_normalization":
        return False, "needs_normalization", (str(row.get("ambiguity_reason") or "").strip()
                                               or "验收含多个箭头，需定向归一化前提、动作与预期")
    if status == "ambiguous":
        return False, "ambiguous", (str(row.get("ambiguity_reason") or "").strip()
                                     or "验收文本无法可靠分离动作与预期，需补全或定向复核")
    if expected:
        if not (input_text or action or row.get("preconditions")):
            return False, "missing_input", "验收有预期但缺少输入或操作步骤"
        # 结构化预期仍在，但验收描述被替换成空泛表述：原文与契约不一致，仍需修订。
        if (criterion and VAGUE_OUTCOME.search(criterion)
                and not OBSERVABLE_OUTCOME.search(criterion)
                and expected not in criterion):
            return False, "vague", "验收描述为空泛表述，且未包含结构化预期"
        return True, "structured", ""
    # 历史规格只有 criterion 文本：用可观察结果识别候选，不直接靠业务关键词放行空泛描述。
    if MEASURABLE.search(criterion):
        return True, "legacy", ""
    if OBSERVABLE_OUTCOME.search(criterion) and not VAGUE_OUTCOME.search(criterion):
        return True, "legacy", ""
    return False, "vague", "验收缺少可观察、可比较的预期结果"


def _issue(rows: list[dict[str, Any]], issue_type: str, message: str, *,
           requirement_ids: list[str] | None = None,
           constraint_ids: list[str] | None = None,
           fix_hint: str = "",
           severity: str | None = None) -> None:
    rows.append({
        "id": f"AUD-{len(rows) + 1:02d}",
        "type": issue_type,
        "label": TYPE_LABEL[issue_type],
        "severity": severity or TYPE_SEVERITY[issue_type],
        "message": message,
        "requirement_ids": requirement_ids or [],
        "constraint_ids": constraint_ids or [],
        "fix_hint": fix_hint,
        "status": "open",
    })


def _concrete_relative_path(value: Any) -> bool:
    text = str(value or "").strip().replace("\\", "/")
    if not text or any(ch in text for ch in " \t\r\n<>*?|"):
        return False
    if re.match(r"^(?:[A-Za-z]:|/|~|https?://)", text) or ".." in text.split("/"):
        return False
    return bool("/" in text or re.search(r"\.[A-Za-z0-9]{1,8}$", text)
                or re.fullmatch(r"[A-Za-z0-9_.-]+/?", text))


def _delivery_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _module_covers_deliverable(module: dict[str, Any], path: Any) -> bool:
    target = _delivery_path(path)
    if not target:
        return False
    writes = [_delivery_path(item) for item in module.get("write_paths") or [] if _delivery_path(item)]
    if not writes:
        return False
    if any(write == target for write in writes):
        return True
    is_dir = target.endswith("/") or (
        "/" not in target and not re.search(r"\.[A-Za-z0-9]{1,8}$", target))
    if is_dir:
        prefix = target if target.endswith("/") else target + "/"
        return any(write.startswith(prefix) or write.rstrip("/") == target.rstrip("/")
                   for write in writes)
    return any(write.endswith("/") and target.startswith(write) for write in writes)


def _interface_contract_problems(row: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if not str(row.get("operation") or "").strip():
        problems.append("缺少业务操作")
    parameters = row.get("parameters")
    if not isinstance(parameters, list) or not parameters:
        problems.append("缺少参数名称/类型/数据结构")
    else:
        for item in parameters:
            if not isinstance(item, dict) or not str(item.get("name") or "").strip():
                problems.append("参数缺少名称")
                break
            if not str(item.get("type") or item.get("datatype")
                       or item.get("structure") or "").strip():
                problems.append("参数缺少类型或结构")
                break
    returns = row.get("returns")
    if not isinstance(returns, dict) or not (
            str(returns.get("type") or "").strip()
            or str(returns.get("description") or "").strip()
            or str(returns.get("structure") or "").strip()
            or returns.get("fields") or returns.get("properties")):
        problems.append("缺少返回结构")
    errors_defined = bool(row.get("error_defined")) or "errors" in row or "error_semantics" in row
    if not errors_defined:
        problems.append("缺少错误语义")
    elif row.get("errors") is not None and not isinstance(row.get("errors"), list):
        problems.append("错误语义格式不合法")
    if not str(row.get("caller") or "").strip():
        problems.append("缺少调用方")
    refs = row.get("requirement_ids")
    if not isinstance(refs, list) or not [str(item) for item in refs if str(item).strip()]:
        problems.append("缺少关联需求")
    acc = row.get("acceptance_ids")
    if not isinstance(acc, list) or not [str(item) for item in acc if str(item).strip()]:
        problems.append("缺少关联 ACC")
    return problems


def audit_spec(spec: Spec, snapshot: Snapshot) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    for item in spec.blocking_open_items:
        if item.get("origin") == "discussion":
            _issue(issues, "DISCUSSION_UNRESOLVED", item["question"],
                   fix_hint="核实该事项并将结论写入规格，再确认交付。")
        elif item.get("origin") == "implementation_risk":
            _issue(issues, "ENGINEERING_TASK_OPEN", item["question"],
                   requirement_ids=list(item.get("impact") or []),
                   fix_hint="完成关联工程任务并提交关闭证据；不能从讨论中移出代替修复。")
    modules = {module_id for row in spec.modules for module_id in [row["id"]]}
    mapped = {row["requirement_id"] for row in spec.mapping}
    accepted = {row["requirement_id"] for row in spec.acceptance}

    # 功能清单模式：模块只来自功能，覆盖率按“功能数”计数。
    # 每个功能都必须有需求引用、模块和验收；缺任何一个都按 blocking 报，
    # 不能因为原文需求没有被全部收录就真空通过。
    feature_mode = any(row.get("origin") == "features" for row in spec.decisions)
    covered_decisions = 0
    covered_modules = 0
    covered_acceptance = 0
    if feature_mode:
        feature_decisions = [row for row in spec.decisions
                             if row.get("origin") == "features"]
        coverage_total = len(feature_decisions)
        modules_for_decision: dict[str, list[str]] = {}
        for module in spec.modules:
            for decision_id in module.get("decision_ids") or []:
                modules_for_decision.setdefault(decision_id, []).append(module["id"])
        acceptance_ids = {row["requirement_id"] for row in spec.acceptance}
        for index, decision in enumerate(feature_decisions, 1):
            refs = [str(item) for item in (decision.get("requirement_ids") or [])
                    if str(item)]
            label = refs[0] if refs else f"功能 {index}"
            scope = str(decision.get("scope") or label)
            if refs:
                covered_decisions += 1
            else:
                _issue(issues, "COVERAGE_MISSING_DECISION",
                       f"功能「{scope}」没有对应需求",
                       fix_hint="把功能映射到 R 编号，或显式退化为 F 编号")
            module_ids = modules_for_decision.get(decision["id"]) or []
            if module_ids:
                covered_modules += 1
            else:
                _issue(issues, "COVERAGE_MISSING_MODULE",
                       f"功能「{scope}」没有对应模块",
                       requirement_ids=refs,
                       fix_hint="为功能补充模块并在 mapping 中登记")
            if refs and any(ref in acceptance_ids for ref in refs):
                covered_acceptance += 1
            else:
                _issue(issues, "COVERAGE_MISSING_ACCEPTANCE",
                       f"功能「{scope}」没有验收条件",
                       requirement_ids=refs,
                       fix_hint="按功能补充可度量的验收条件")
    else:
        decisions = {}
        for row in spec.decisions:
            if not row.get("requirement_ids"):
                continue
            req_id = row["requirement_ids"][0]
            if req_id not in decisions or decisions[req_id].get("satisfies") == "declined":
                if row.get("satisfies") != "declined" or req_id not in decisions:
                    decisions[req_id] = row
        coverage_total = len(snapshot.requirements)
        for requirement in snapshot.requirements:
            rid = requirement["id"]
            decision = decisions.get(rid)
            if decision is None:
                _issue(issues, "COVERAGE_MISSING_DECISION",
                       f"{rid}「{requirement['text']}」没有对应决策",
                       requirement_ids=[rid], fix_hint="为该需求补一条决策")
            else:
                covered_decisions += 1
                if decision["satisfies"] != "full":
                    _issue(issues, "REQUIREMENT_OVERRIDDEN",
                           f"{rid}「{requirement['text']}」未被完全满足：{decision['choice']}",
                           requirement_ids=[rid],
                           fix_hint="确认是否放宽约束，或把该需求正式列为非目标")
                module_ids = [row["module_ids"] for row in spec.mapping
                              if row["requirement_id"] == rid]
                if not module_ids or not module_ids[0]:
                    _issue(issues, "COVERAGE_MISSING_MODULE",
                           f"{rid}「{requirement['text']}」没有对应模块",
                           requirement_ids=[rid], fix_hint="补充模块并在 mapping 中登记")
                else:
                    covered_modules += 1
            if rid not in accepted:
                _issue(issues, "COVERAGE_MISSING_ACCEPTANCE",
                       f"{rid}「{requirement['text']}」没有验收条件",
                       requirement_ids=[rid], fix_hint="补充可度量的验收条件")
        covered_acceptance = len(accepted & snapshot.ids("requirement"))

    if mapped != snapshot.ids("requirement") and not feature_mode:
        missing = snapshot.ids("requirement") - mapped
        _issue(issues, "MAPPING_INCONSISTENT",
               f"映射表缺少需求：{', '.join(sorted(missing)) or '—'}",
               fix_hint="补齐 R→M 映射")

    mapping_modules = {module_id for row in spec.mapping for module_id in row["module_ids"]}
    unknown = mapping_modules - modules
    if unknown:
        _issue(issues, "MAPPING_INCONSISTENT",
               f"映射表引用了不存在的模块：{', '.join(sorted(unknown))}",
               fix_hint="修正 mapping 中的模块编号")
    support_module_ids = {
        str(module.get("id") or "") for module in spec.modules
        if isinstance(module, dict)
        and str(module.get("module_kind") or "").casefold() == "support"
    }
    orphans = modules - mapping_modules - support_module_ids
    if orphans:
        _issue(issues, "MAPPING_INCONSISTENT",
               f"模块没有登记到任何需求：{', '.join(sorted(orphans))}",
               fix_hint="为模块补充 requirement_ids 并登记映射")

    missing_estimates = [module for module in spec.modules
                         if not isinstance(module.get("estimate_days"), (int, float))]
    if missing_estimates:
        _issue(issues, "ESTIMATE_MISSING",
               "以下模块缺少估时："
               + "、".join(f"{row['id']} {row['name']}" for row in missing_estimates),
               requirement_ids=list(dict.fromkeys(
                   ref for row in missing_estimates
                   for ref in (row.get("requirement_ids") or []))),
               fix_hint="补齐草案工作包估算后再确认规格")

    for decision in spec.decisions:
        if not str(decision.get("reason") or "").strip():
            _issue(issues, "DECISION_NO_REASON",
                   f"{decision['id']} 没有写决策理由",
                   requirement_ids=list(decision.get("requirement_ids") or []),
                   fix_hint="补充选择该方案的理由与约束依据")
        if not (decision.get("requirement_ids") or decision.get("claim_ids")
                or decision.get("draft_ids")):
            _issue(issues, "DECISION_NO_SOURCE",
                   f"{decision['id']} 没有可追溯的需求、观点或方案来源",
                   fix_hint="补充 requirement_ids / claim_ids / draft_ids")
    design_contract = getattr(spec, "design_contract", None)
    new_design = isinstance(design_contract, dict)
    known_acceptance_ids = {str(row.get("id") or "") for row in spec.acceptance
                            if isinstance(row, dict) and row.get("id")}
    known_requirement_ids = snapshot.ids("requirement")
    if new_design and not design_contract.get("has_design"):
        _issue(issues, "DESIGN_CONTRACT_MISSING",
               "规格缺少方案阶段冻结的工程边界设计（模块接口、共享资源、依赖与交付路径）",
               fix_hint="在方案阶段补齐设计边界并重新生成规格，不能用占位接口或描述性交付物代替",
               severity="blocking")
        issues[-1]["blocking"] = True
    for module in spec.modules:
        if module.get("estimate_days") is None:
            name = str(module.get("name") or "")
            covered = any("估算" in str(row.get("question") or "")
                          and (name in str(row.get("question") or "")
                               or module["id"] in (row.get("impact") or []))
                          for row in spec.open_items)
            if not covered:
                _issue(issues, "ESTIMATE_MISSING",
                       f"{module['id']} {name} 缺少估算，且没有待确认记录",
                       fix_hint="补充估算或在 open_items 标记待补")

    module_ids = {str(row.get("id") or "") for row in spec.modules
                  if isinstance(row, dict) and row.get("id")}
    known_requirement_ids = snapshot.ids("requirement")
    # 名称/职责/写路径重复只形成审查项，不按名称相似度自动合并。
    for index, left in enumerate(spec.modules):
        if not isinstance(left, dict):
            continue
        left_id = str(left.get("id") or "")
        left_refs = set(str(ref) for ref in (left.get("requirement_ids") or []))
        left_paths = {str(path).replace("\\", "/") for path in (left.get("write_paths") or [])}
        left_resp = re.sub(r"\s+", "", str(left.get("responsibility") or "")).lower()
        left_name = re.sub(r"[（(]\d+[）)]$", "", str(left.get("name") or "").strip())
        for right in spec.modules[index + 1:]:
            if not isinstance(right, dict):
                continue
            right_id = str(right.get("id") or "")
            right_refs = set(str(ref) for ref in (right.get("requirement_ids") or []))
            right_paths = {str(path).replace("\\", "/") for path in (right.get("write_paths") or [])}
            right_resp = re.sub(r"\s+", "", str(right.get("responsibility") or "")).lower()
            right_name = re.sub(r"[（(]\d+[）)]$", "", str(right.get("name") or "").strip())
            reasons = []
            if left_paths & right_paths:
                reasons.append("写路径重叠：" + "、".join(sorted(left_paths & right_paths)[:3]))
            if left_resp and left_resp == right_resp:
                reasons.append("职责描述重复")
            if (left_name and left_name == right_name
                    and left_refs and left_refs == right_refs):
                reasons.append("名称与关联需求相同")
            if reasons:
                _issue(issues, "MODULE_OVERLAP",
                       f"模块 {left_id} 与 {right_id} 可能重复或职责重叠：" + "；".join(reasons),
                       requirement_ids=sorted(left_refs | right_refs),
                       fix_hint="先由审查确认是否需要合并；若合并必须同步接口、依赖、需求和 ACC 映射")
                issues[-1].update(module_ids=[left_id, right_id], review_required=True)

    for problem in validate_shared_resource_contracts(spec):
        issue_type = str(problem.get("type") or "SHARED_RESOURCE_CONFLICT")
        issues.append({
            "id": f"AUD-{len(issues) + 1:02d}",
            "type": issue_type,
            "label": TYPE_LABEL.get(issue_type, issue_type),
            "severity": TYPE_SEVERITY.get(issue_type, "blocking"),
            "message": str(problem.get("message") or ""),
            "requirement_ids": [],
            "constraint_ids": [],
            "module_ids": list(problem.get("module_ids") or []),
            "evidence": deepcopy(problem.get("evidence") or {}),
            "fix_hint": "确定唯一维护方与访问接口，引用同一有效契约版本，不得各自重定义不兼容契约",
            "status": "open",
        })

    module_by_id = {str(row.get("id") or ""): row for row in spec.modules
                    if isinstance(row, dict) and row.get("id")}
    for resource in collect_shared_resources(spec):
        owner = str(resource.get("owner_module") or "")
        for consumer in resource.get("consumer_modules") or []:
            consumer_id = str(consumer)
            if not owner or not consumer_id or owner == consumer_id:
                continue
            module = module_by_id.get(consumer_id)
            if module is not None and owner in module_by_id and owner not in (
                    module.get("depends_on") or []):
                _issue(issues, "MODULE_DEPENDENCY_MISSING",
                       f"模块 {consumer_id} 使用共享资源 {resource.get('id')}，"
                       f"但未依赖维护方 {owner}",
                       requirement_ids=list(module.get("requirement_ids") or []),
                       fix_hint="使用共享资源时依赖有效维护方或既定公共契约，不能只清空依赖")
                issues[-1].update(blocking=True, module_ids=[consumer_id, owner],
                                  evidence={"resource_id": resource.get("id"),
                                            "owner_module": owner,
                                            "consumer_module": consumer_id})

    if new_design:
        from .spec import _design_state_issues

        canonical = design_contract.get("design") if isinstance(
            design_contract.get("design"), dict) else {}
        canonical_modules = {
            str(row.get("module_id") or ""): row
            for row in (canonical.get("modules") or []) if isinstance(row, dict)
        }
        module_rows = []
        for module in spec.modules:
            base_row = canonical_modules.get(str(module.get("id") or ""), {})
            module_rows.append({
                "module_id": module.get("id"),
                "module_key": module.get("module_key") or base_row.get("module_key")
                or module.get("name"),
                "name": module.get("name"),
                "responsibility": module.get("responsibility"),
                "kind": module.get("module_kind") or base_row.get("kind") or "",
                "necessity": module.get("support_necessity") or base_row.get("necessity") or "",
                "source": module.get("design_source") or base_row.get("source") or "",
                "requirement_ids": list(module.get("requirement_ids") or []),
            })
        audit_deliverables = (spec.delivery_contract or {}).get("deliverables") or {}
        trial = {
            "modules": spec.modules,
            "design": {"design_gaps": []},
            "acceptance": spec.acceptance,
            "deliverables": audit_deliverables,
            "startup": canonical.get("startup") or audit_deliverables.get("startup") or {},
            "errors": (design_contract.get("conversion") or {}).get("errors") or [],
            "unresolved_calls": design_contract.get("unresolved_calls") or [],
            "canonical": {
                "modules": module_rows,
                "shared_resources": design_contract.get("shared_resources")
                or (spec.delivery_contract or {}).get("shared_resources") or [],
                "navigation": canonical.get("navigation") or {},
                "pages": canonical.get("pages") or audit_deliverables.get("pages") or [],
            },
        }
        for item in _design_state_issues(snapshot, trial,
                                         contract=spec.delivery_contract):
            issue_type = str(item.get("type") or item.get("code")
                             or "DESIGN_CONVERSION_ERROR")
            _issue(issues, issue_type, str(item.get("message") or item.get("issue") or ""),
                   requirement_ids=list(item.get("requirement_ids") or []),
                   fix_hint="按统一设计转换检查修正设计/交付/启动关系；未补齐前不能确认规格",
                   severity=item.get("severity") or "blocking")
            issues[-1]["blocking"] = bool(item.get("blocking", True))
            if item.get("module_ids"):
                issues[-1]["module_ids"] = list(item.get("module_ids") or [])
        for item in spec.open_items:
            if (str(item.get("origin") or "") == "design"
                    and item.get("blocking") and not item.get("resolution")):
                _issue(issues, "DESIGN_GAP_UNRESOLVED",
                       f"关键设计缺口未解决：{item.get('question') or '未说明'}",
                       requirement_ids=list(item.get("impact") or []),
                       fix_hint="通过现有定向设计修订机制补齐设计；未补齐前不能 ready_for_coding",
                       severity="blocking")
                issues[-1]["blocking"] = True

    verified = 0
    active_rows = [*spec.decisions, *spec.modules]
    active_text = " ".join(str(row.get("choice") or row.get("responsibility", ""))
                           for row in active_rows)
    feedback_fields = {(
        row["target"]["id"], row["target"]["field"])
        for row in spec.revisions if row.get("action") == "human_feedback"
        and (row.get("target") or {}).get("artifact") == "spec"}
    def _third_party_issue(*, constraint_id: str, constraint_text: str,
                           target_kind: str, target_id: str, candidate: str,
                           subject: str = "第三方依赖") -> None:
        if any(row.get("type") in {"CONSTRAINT_VIOLATION", "CONSTRAINT_UNCERTAIN"}
               and (row.get("evidence") or {}).get("target_id") == target_id
               and constraint_id in (row.get("constraint_ids") or [])
               for row in issues):
            return
        issues.append({
            "id": f"AUD-{len(issues) + 1:02d}",
            "type": "CONSTRAINT_VIOLATION",
            "label": TYPE_LABEL["CONSTRAINT_VIOLATION"],
            "severity": "blocking",
            "message": f"{target_id} 与约束「{constraint_text}」结构冲突：{subject}（候选：{candidate[:120]}）",
            "requirement_ids": [],
            "constraint_ids": [constraint_id],
            "status": "open",
            "blocking": True,
            "review_required": False,
            "fix_hint": "按用户硬约束调整选定方案/决定/模块依赖/交付契约；不能只删描述词掩盖实际依赖",
            "evidence": {
                "constraint_id": constraint_id, "constraint": constraint_text,
                "subject": subject, "target_kind": target_kind,
                "target_id": target_id, "candidate": candidate,
                "snippet": candidate[:200],
                "conflict_sides": [
                    {"kind": "constraint", "id": constraint_id, "text": constraint_text},
                    {"kind": target_kind, "id": target_id, "text": candidate},
                ],
                "structural": True,
            },
        })

    def _third_party_clue(*, constraint_id: str, constraint_text: str,
                          target_kind: str, target_id: str, candidate: str) -> None:
        """自然语言/文本 import 命中只作为线索，交现有定向复核，不直接阻断。"""
        if any(row.get("type") in {"CONSTRAINT_VIOLATION", "CONSTRAINT_UNCERTAIN"}
               and (row.get("evidence") or {}).get("target_id") == target_id
               and constraint_id in (row.get("constraint_ids") or [])
               for row in issues):
            return
        _issue(issues, "CONSTRAINT_UNCERTAIN",
               f"{target_id} 的文本可能引入第三方依赖，与约束「{constraint_text}」需定向复核",
               constraint_ids=[constraint_id],
               fix_hint="核对原文是否真的引入该依赖；确认冲突后修订，仅疑似则保留说明")
        issues[-1].update(review_required=True, blocking=False, evidence={
            "constraint_id": constraint_id, "constraint": constraint_text,
            "subject": "第三方依赖", "target_kind": target_kind,
            "target_id": target_id, "candidate": candidate,
            "snippet": candidate[:200], "structural": False,
        })

    def _structured_dependencies(row: dict[str, Any]) -> str:
        parts: list[str] = []
        for key in ("external_dependencies", "dependencies",
                    "third_party_dependencies", "packages"):
            raw = row.get(key)
            if isinstance(raw, str):
                parts.append(raw)
            elif isinstance(raw, (list, tuple, set)):
                parts.extend(str(item) for item in raw if isinstance(item, (str, int, float)))
            elif isinstance(raw, dict):
                parts.extend(f"{name} {value}" for name, value in raw.items())
        return " ".join(parts)

    contract = spec.delivery_contract if isinstance(spec.delivery_contract, dict) else {}
    for constraint in snapshot.constraints:
        text = constraint["text"]
        cid = constraint["id"]
        days = deadline_days(text)
        people = headcount(text)
        subjects = forbidden_subjects(text)
        dep_limited = dependency_limited_subject(text)

        if days:
            verified += 1
            if spec.effort["commit_days"] > days:
                _issue(issues, "CONSTRAINT_CONFLICT",
                       f"承诺 {spec.effort['commit_days']} 天，超出期限 {days} 天",
                       constraint_ids=[cid],
                       fix_hint="裁剪范围、延长工期或增加人力")
            continue
        if people:
            verified += 1
            if len(spec.modules) > people * 2:
                _issue(issues, "CONSTRAINT_RISK",
                       f"{len(spec.modules)} 个模块与 {people} 名开发不匹配，并行度过高",
                       constraint_ids=[cid], fix_hint="合并模块或减少并行工作流")
            continue
        if subjects:
            verified += 1
            for module in spec.modules:
                for field in ("name", "responsibility"):
                    if (module["id"], field) not in feedback_fields:
                        continue
                    candidate = str(module.get(field) or "")
                    outcome = assess_constraint(text, candidate)
                    if outcome["status"] == "consistent":
                        continue
                    _issue(issues, "CONSTRAINT_UNCERTAIN",
                           f"修订的模块字段 {module['id']}.{field} 与约束「{text}」需要定向复核",
                           requirement_ids=module["requirement_ids"], constraint_ids=[cid],
                           fix_hint="核对建议内容与现有硬约束，明确模块实现边界")
                    issues[-1].update(review_required=True, evidence={
                        "constraint": text, "subject": outcome["subject"], "target_ref": module["id"],
                        "candidate": candidate, "snippet": outcome["evidence"],
                    })
            conflict = None
            uncertain = None
            for row in spec.decisions:
                if row["satisfies"] == "declined":
                    continue
                result = assess_constraint(text, str(row.get("choice") or ""))
                if result["status"] == "conflict" and conflict is None:
                    conflict = (row, result)
                elif result["status"] == "uncertain" and uncertain is None:
                    uncertain = (row, result)
            if conflict:
                decision, result = conflict
                if dep_limited:
                    _third_party_issue(
                        constraint_id=cid, constraint_text=text,
                        target_kind="decision", target_id=decision["id"],
                        candidate=str(decision.get("choice") or ""),
                        subject=str(result.get("subject") or "第三方依赖"))
                else:
                    issue_id = f"AUD-{len(issues) + 1:02d}"
                    issues.append({
                        "id": issue_id, "type": "CONSTRAINT_VIOLATION",
                        "label": TYPE_LABEL["CONSTRAINT_VIOLATION"],
                        "severity": TYPE_SEVERITY["CONSTRAINT_VIOLATION"],
                        "message": f"{decision['id']} 包含被约束排除的内容：{result['subject']}",
                        "requirement_ids": list(decision["requirement_ids"]),
                        "constraint_ids": [cid], "status": "open",
                        "review_required": True, "blocking": False,
                        "fix_hint": "由当前版本审查角色核对原文证据：确认冲突后修订目标条目；无法确定则定向复核",
                        "evidence": {
                            "constraint": text, "subject": result["subject"],
                            "decision_id": decision["id"],
                            "candidate": str(decision.get("choice") or ""),
                            "snippet": result["evidence"],
                        },
                    })
            elif uncertain:
                decision, result = uncertain
                issue_id = f"AUD-{len(issues) + 1:02d}"
                issues.append({
                    "id": issue_id, "type": "CONSTRAINT_UNCERTAIN",
                    "label": TYPE_LABEL["CONSTRAINT_UNCERTAIN"],
                    "severity": TYPE_SEVERITY["CONSTRAINT_UNCERTAIN"],
                    "message": f"{decision['id']} 与约束「{text}」的关系无法确定，需定向复核",
                    "requirement_ids": list(decision["requirement_ids"]),
                    "constraint_ids": [cid], "status": "open",
                    "review_required": True, "blocking": False,
                    "fix_hint": "只复核该约束与对应决策，明确补充实现边界或修订约束表述",
                    "evidence": {
                        "constraint": text, "subject": result["subject"],
                        "decision_id": decision["id"],
                        "candidate": str(decision.get("choice") or ""),
                        "snippet": result["evidence"],
                    },
                })
            if dep_limited:
                for decision in spec.decisions:
                    if decision.get("satisfies") == "declined":
                        continue
                    declared = _structured_dependencies(decision)
                    if declared and introduces_third_party_dependency(declared):
                        _third_party_issue(
                            constraint_id=cid, constraint_text=text,
                            target_kind="decision",
                            target_id=str(decision.get("id") or ""),
                            candidate=declared[:300])
                for module in spec.modules:
                    declared = _structured_dependencies(module)
                    if declared and introduces_third_party_dependency(declared):
                        _third_party_issue(
                            constraint_id=cid, constraint_text=text,
                            target_kind="module", target_id=str(module.get("id") or ""),
                            candidate=declared[:300])
                    candidate = " ".join(
                        [str(module.get("responsibility") or "")]
                        + [str(item.get("input") or "") + " " + str(item.get("output") or "")
                           for item in module.get("interfaces") or [] if isinstance(item, dict)])
                    if introduces_third_party_dependency(candidate):
                        _third_party_clue(
                            constraint_id=cid, constraint_text=text,
                            target_kind="module", target_id=str(module.get("id") or ""),
                            candidate=candidate)
                if introduces_third_party_dependency(str(spec.architecture or "")):
                    _third_party_clue(
                        constraint_id=cid, constraint_text=text,
                        target_kind="architecture", target_id="architecture",
                        candidate=str(spec.architecture or ""))
                contract_text = " ".join(str(contract.get(key) or "") for key in (
                    "entry", "start", "error_semantics", "capability"))
                if introduces_third_party_dependency(contract_text):
                    _third_party_clue(
                        constraint_id=cid, constraint_text=text,
                        target_kind="delivery_contract",
                        target_id="delivery_contract",
                        candidate=contract_text)
                declared_contract = _structured_dependencies(contract)
                if declared_contract and introduces_third_party_dependency(declared_contract):
                    _third_party_issue(
                        constraint_id=cid, constraint_text=text,
                        target_kind="delivery_contract",
                        target_id="delivery_contract",
                        candidate=declared_contract[:300])
                if contract.get("allows_external_dependencies") is True:
                    _third_party_issue(
                        constraint_id=cid, constraint_text=text,
                        target_kind="delivery_contract",
                        target_id="delivery_contract.allows_external_dependencies",
                        candidate="allows_external_dependencies=true")
            continue
        _issue(issues, "CONSTRAINT_UNVERIFIED", f"{cid}「{text}」没有核对方式",
               constraint_ids=[cid], fix_hint="写明如何验证该约束")

    if contract.get("allows_external_dependencies") is False:
        for row in spec.decisions:
            if row.get("satisfies") == "declined":
                continue
            choice = str(row.get("choice") or "")
            if introduces_third_party_dependency(choice):
                _third_party_issue(
                    constraint_id="delivery_contract.allows_external_dependencies",
                    constraint_text="交付契约要求不使用外部依赖（仅标准库/零第三方依赖）",
                    target_kind="decision", target_id=str(row.get("id") or ""),
                    candidate=choice)
            declared = _structured_dependencies(row)
            if declared and introduces_third_party_dependency(declared):
                _third_party_issue(
                    constraint_id="delivery_contract.allows_external_dependencies",
                    constraint_text="交付契约要求不使用外部依赖（仅标准库/零第三方依赖）",
                    target_kind="decision", target_id=str(row.get("id") or ""),
                    candidate=declared[:300])
        for module in spec.modules:
            declared = _structured_dependencies(module)
            if declared and introduces_third_party_dependency(declared):
                _third_party_issue(
                    constraint_id="delivery_contract.allows_external_dependencies",
                    constraint_text="交付契约要求不使用外部依赖（仅标准库/零第三方依赖）",
                    target_kind="module", target_id=str(module.get("id") or ""),
                    candidate=declared[:300])
            candidate = " ".join(
                [str(module.get("responsibility") or "")]
                + [str(item.get("input") or "") + " " + str(item.get("output") or "")
                   for item in module.get("interfaces") or [] if isinstance(item, dict)])
            if introduces_third_party_dependency(candidate):
                _third_party_clue(
                    constraint_id="delivery_contract.allows_external_dependencies",
                    constraint_text="交付契约要求不使用外部依赖（仅标准库/零第三方依赖）",
                    target_kind="module", target_id=str(module.get("id") or ""),
                    candidate=candidate)
        if introduces_third_party_dependency(str(spec.architecture or "")):
            _third_party_clue(
                constraint_id="delivery_contract.allows_external_dependencies",
                constraint_text="交付契约要求不使用外部依赖（仅标准库/零第三方依赖）",
                target_kind="architecture", target_id="architecture",
                candidate=str(spec.architecture or ""))
        declared_contract = _structured_dependencies(contract)
        if declared_contract and introduces_third_party_dependency(declared_contract):
            _third_party_issue(
                constraint_id="delivery_contract.allows_external_dependencies",
                constraint_text="交付契约要求不使用外部依赖（仅标准库/零第三方依赖）",
                target_kind="delivery_contract", target_id="delivery_contract",
                candidate=declared_contract[:300])

    measurable = 0
    ambiguous = 0
    frozen_semantics: dict[str, dict[str, Any]] = {}
    for requirement in getattr(snapshot, "requirements", []) or []:
        ids = requirement.get("acceptance_ids") or []
        semantics = requirement.get("acceptance_semantics") or []
        for index, semantic in enumerate(semantics):
            if not isinstance(semantic, dict):
                continue
            key = str(ids[index] if index < len(ids) else
                      semantic.get("source_id") or "")
            if key:
                frozen_semantics[key] = semantic
    seen_acceptance: dict[str, dict[str, Any]] = {}
    seen_source: dict[str, dict[str, Any]] = {}
    seen_merge_keys: dict[tuple[str, tuple[str, ...]], str] = {}
    for row in spec.acceptance:
        row_id = str(row.get("id") or "")
        source_id = str(row.get("source_acceptance_id") or "")
        merge_key = (str(row.get("requirement_id") or ""),
                     acceptance_merge_key(str(row.get("raw") or row.get("criterion") or "")))
        if merge_key[1] and merge_key in seen_merge_keys:
            _issue(issues, "ACCEPTANCE_DUPLICATE",
                   f"验收 {row_id} 与 {seen_merge_keys[merge_key]} 具有相同条件、动作和预期结果",
                   requirement_ids=[row["requirement_id"]],
                   fix_hint="在冻结前受控合并并保留来源映射；冻结后调整必须生成新版本，不能静默删改")
            issues[-1].update(review_required=True,
                              acceptance_ids=[seen_merge_keys[merge_key], row_id])
        elif merge_key[1]:
            seen_merge_keys[merge_key] = row_id
        # 同编号/同来源的验收不能被悄悄替换成不同预期。
        checks = [(row_id, seen_acceptance, "验收编号")]
        if source_id:
            checks.append((source_id, seen_source, "来源验收编号"))
        for key, table, label in checks:
            if not key:
                continue
            previous = table.get(key)
            if previous is None:
                table[key] = row
                continue
            prev_expected = str(previous.get("expected") or "").strip()
            prev_input = str(previous.get("input") or "").strip()
            prev_criterion = str(previous.get("criterion") or "").strip()
            if (prev_expected != str(row.get("expected") or "").strip()
                    or prev_input != str(row.get("input") or "").strip()
                    or prev_criterion != str(row.get("criterion") or "").strip()):
                _issue(issues, "ACCEPTANCE_CONFLICT",
                       f"{label} {key} 存在不同验收预期：{prev_criterion[:40]} / "
                       f"{str(row.get('criterion') or '')[:40]}",
                       requirement_ids=[row["requirement_id"]],
                       fix_hint="核对冻结验收原文，同一编号只能绑定同一业务预期")
            elif label == "验收编号" and previous is not row:
                _issue(issues, "ACCEPTANCE_CONFLICT",
                       f"验收编号 {key} 重复出现",
                       requirement_ids=[row["requirement_id"]],
                       fix_hint="为重复验收分配独立编号")
        if str(row.get("origin") or "") == "frozen_requirement":
            source = row.get("source") if isinstance(row.get("source"), dict) else {}
            if not source_id or (source.get("requirement_id") and
                                 str(source.get("requirement_id")) != row["requirement_id"]):
                _issue(issues, "ACCEPTANCE_SOURCE_INVALID",
                       f"{row['id']} 缺少可追溯的冻结验收来源编号",
                       requirement_ids=[row["requirement_id"]],
                       fix_hint="从冻结基线的验收索引补齐 source_acceptance_id")
            raw = str(row.get("raw") or "")
            if raw:
                from .acceptance import parse_acceptance
                parsed = (frozen_semantics.get(source_id)
                          or frozen_semantics.get(row_id)
                          or parse_acceptance(raw))
                if parsed["parse_status"] == "structured":
                    if (str(row.get("expected") or "").strip()
                            and str(row.get("expected") or "").strip() != parsed["expected"]):
                        _issue(issues, "ACCEPTANCE_CONFLICT",
                               f"{row['id']} 的预期与冻结验收原文不一致",
                               requirement_ids=[row["requirement_id"]],
                               fix_hint="恢复冻结验收原文的预期，或走需求修订与新版本冻结")
                    if (str(row.get("input") or "").strip()
                            and str(row.get("input") or "").strip() != parsed["input"]):
                        _issue(issues, "ACCEPTANCE_CONFLICT",
                               f"{row['id']} 的输入/操作与冻结验收原文不一致",
                               requirement_ids=[row["requirement_id"]],
                               fix_hint="恢复冻结验收原文的输入/操作，或走需求修订与新版本冻结")
        ok, kind, reason = _acceptance_decidability(row)
        if ok:
            measurable += 1
        else:
            if kind == "ambiguous":
                ambiguous += 1
            issue_type = ("ACCEPTANCE_CONVERSION_FAILED"
                          if kind == "conversion_failed" else
                          "ACCEPTANCE_NEEDS_NORMALIZATION"
                          if kind == "needs_normalization"
                          else "ACCEPTANCE_NOT_MEASURABLE")
            _issue(issues, issue_type,
                   f"{row['id']} 不满足可判定条件（{reason}）："
                   f"{row.get('criterion') or row.get('raw') or ''}",
                   requirement_ids=[row["requirement_id"]],
                   fix_hint=("修复验收文本转换程序或补齐原始验收结构，不能请模型改写验收来绕过"
                             if kind == "conversion_failed" else
                             "补全动作/输入与预期后重新校验，歧义项进入定向复核"
                             if kind != "missing_input"
                             else "补充输入或操作步骤，不得只用套话填充预期"))

    for non_goal in spec.non_goals:
        choice = str(non_goal.get("choice", ""))
        if choice and choice in active_text:
            _issue(issues, "NON_GOAL_OVERLAP",
                   f"非目标「{non_goal['item']}」仍出现在方案中",
                   requirement_ids=non_goal.get("requirement_ids", []),
                   fix_hint="从模块职责或决策中移除该内容")

    counts = {
        "blocking": sum(1 for row in issues if row["severity"] == "blocking"),
        "major": sum(1 for row in issues if row["severity"] == "major"),
        "minor": sum(1 for row in issues if row["severity"] == "minor"),
    }
    counts["total"] = len(issues)
    uncertain_constraint = any(row["type"] == "CONSTRAINT_UNCERTAIN" for row in issues)
    passed = counts["blocking"] == 0 and not uncertain_constraint
    if not passed:
        verdict = "needs_revision"
    elif counts["major"] or counts["minor"]:
        verdict = "passed_with_notes"
    else:
        verdict = "passed"
    return {
        "spec_ref": {"spec_id": spec.spec_id, "version": spec.version,
                     "hash": spec.hash},
        "snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                         "version": snapshot.version, "hash": snapshot.hash},
        "issues": issues,
        "counts": counts,
        "passed": passed,
        "verdict": verdict,
        "ready_for_coding": verdict != "needs_revision",
        "checks": {
            "coverage": {"requirements": coverage_total,
                         "with_decision": covered_decisions,
                         "with_module": covered_modules,
                         "with_acceptance": covered_acceptance},
            "constraints": {"total": len(snapshot.constraints), "verified": verified},
            "acceptance": {"total": len(spec.acceptance), "measurable": measurable,
                           "ambiguous": ambiguous},
        },
    }


def audit_hash(audit: dict[str, Any]) -> str:
    return content_hash({"spec_ref": audit["spec_ref"], "issues": audit["issues"],
                         "checks": audit["checks"]})


def save_audit(audit: dict[str, Any], directory: str | Path, version: int) -> Path:
    root = Path(directory)
    payload = {**audit, "hash": audit_hash(audit)}
    write_json(root / f"audit.v{version}.json", payload)
    write_json(root / "audit.json", payload)
    return root / f"audit.v{version}.json"
