"""规格自审查：需求覆盖、约束冲突、验收条件三类确定性检查。

审查不看模型措辞，只看规格里的结构化字段，因此结论可复现：
- 覆盖：每条需求是否有决策、模块、验收项；
- 冲突：期限是否小于估算、人力是否撑不住并行度、是否包含被禁止的内容；
- 验收：每条验收条件是否可度量（阈值、数量、比例或明确判定方式）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .constraints import assess_constraint, deadline_days, forbidden_subjects, headcount
from .snapshot import Snapshot
from .spec import Spec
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
    "ESTIMATE_MISSING": "major",
    "ESTIMATE_MISSING": "major",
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
    "ESTIMATE_MISSING": "模块缺少估算",
    "ESTIMATE_MISSING": "模块缺少估时",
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
        decisions = {row["requirement_ids"][0]: row for row in spec.decisions
                     if row["requirement_ids"]}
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
    orphans = modules - mapping_modules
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
    for module in spec.modules:
        for index, row in enumerate(module.get("interfaces") or []):
            if not str(row.get("input") or "").strip() or not str(row.get("output") or "").strip():
                _issue(issues, "INTERFACE_INCOMPLETE",
                       f"{module['id']} 接口 {row.get('name') or index + 1} 缺少输入或输出",
                       fix_hint="补齐接口入参与出参")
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

    verified = 0
    active_rows = [*spec.decisions, *spec.modules]
    active_text = " ".join(str(row.get("choice") or row.get("responsibility", ""))
                           for row in active_rows)
    feedback_fields = {(
        row["target"]["id"], row["target"]["field"])
        for row in spec.revisions if row.get("action") == "human_feedback"
        and (row.get("target") or {}).get("artifact") == "spec"}
    for constraint in snapshot.constraints:
        text = constraint["text"]
        cid = constraint["id"]
        days = deadline_days(text)
        people = headcount(text)
        subjects = forbidden_subjects(text)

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
            continue
        _issue(issues, "CONSTRAINT_UNVERIFIED", f"{cid}「{text}」没有核对方式",
               constraint_ids=[cid], fix_hint="写明如何验证该约束")

    measurable = 0
    ambiguous = 0
    seen_acceptance: dict[str, dict[str, Any]] = {}
    seen_source: dict[str, dict[str, Any]] = {}
    for row in spec.acceptance:
        row_id = str(row.get("id") or "")
        source_id = str(row.get("source_acceptance_id") or "")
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
                from .spec import _parse_acceptance_text
                parsed = _parse_acceptance_text(raw)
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
            _issue(issues, "ACCEPTANCE_NOT_MEASURABLE",
                   f"{row['id']} 不满足可判定条件（{reason}）："
                   f"{row.get('criterion') or row.get('raw') or ''}",
                   requirement_ids=[row["requirement_id"]],
                   fix_hint=("补全动作/输入与预期后重新校验，歧义项进入定向复核"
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
