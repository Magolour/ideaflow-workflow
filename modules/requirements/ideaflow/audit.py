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

from .constraints import constraint_rules, deadline_days, forbidden_subjects, headcount, shares_topic
from .drafts import NEGATIONS
from .snapshot import Snapshot
from .spec import Spec
from .storage import content_hash, write_json

TYPE_SEVERITY = {
    "PRD_INCONSISTENT": "blocking",
    "WRITE_PATH_CONFLICT": "blocking",
    "COVERAGE_MISSING_DECISION": "blocking",
    "COVERAGE_MISSING_MODULE": "blocking",
    "COVERAGE_MISSING_ACCEPTANCE": "blocking",
    "REQUIREMENT_OVERRIDDEN": "blocking",
    "CONSTRAINT_CONFLICT": "blocking",
    "CONSTRAINT_VIOLATION": "blocking",
    "CONSTRAINT_RISK": "major",
    "CONSTRAINT_UNVERIFIED": "major",
    "ACCEPTANCE_NOT_MEASURABLE": "major",
    "MAPPING_INCONSISTENT": "major",
    "NON_GOAL_OVERLAP": "major",
    "DECISION_NO_REASON": "blocking",
    "DECISION_NO_SOURCE": "blocking",
    "INTERFACE_INCOMPLETE": "major",
    "ESTIMATE_MISSING": "major",
    "SRS_TRACE_INCONSISTENT": "blocking",
    "SRS_REQUIREMENT_CONTRADICTION": "blocking",
    "SRS_INTERFACE_PLACEHOLDER": "blocking",
    "SRS_OPEN_BLOCKER": "blocking",
    "SRS_QUALITY_BELOW_THRESHOLD": "blocking",
}
TYPE_LABEL = {
    "PRD_INCONSISTENT": "签核、验收或追溯信息不一致",
    "WRITE_PATH_CONFLICT": "模块写入路径冲突",
    "COVERAGE_MISSING_DECISION": "需求没有对应决策",
    "COVERAGE_MISSING_MODULE": "需求没有对应模块",
    "COVERAGE_MISSING_ACCEPTANCE": "需求没有验收条件",
    "REQUIREMENT_OVERRIDDEN": "需求被降级或未满足",
    "CONSTRAINT_CONFLICT": "估算与期限冲突",
    "CONSTRAINT_VIOLATION": "方案违反禁止项",
    "CONSTRAINT_RISK": "人力与并行度不匹配",
    "CONSTRAINT_UNVERIFIED": "约束没有核对方式",
    "ACCEPTANCE_NOT_MEASURABLE": "验收条件不可度量",
    "MAPPING_INCONSISTENT": "需求与模块映射不一致",
    "NON_GOAL_OVERLAP": "非目标与方案范围重叠",
    "DECISION_NO_REASON": "决策缺少理由",
    "DECISION_NO_SOURCE": "决策缺少来源",
    "INTERFACE_INCOMPLETE": "接口缺少输入或输出",
    "ESTIMATE_MISSING": "模块缺少估时",
    "SRS_TRACE_INCONSISTENT": "AI-SRS 追溯链不一致",
    "SRS_REQUIREMENT_CONTRADICTION": "有效条款相互矛盾",
    "SRS_INTERFACE_PLACEHOLDER": "接口未形成开发契约",
    "SRS_OPEN_BLOCKER": "仍有规格阻断未解决",
    "SRS_QUALITY_BELOW_THRESHOLD": "AI-SRS 质量分低于放行线",
}

MEASURABLE = re.compile(
    r"\d+\s*(?:%|台|步|小时|分钟|天|人|次|条|ms|秒)|[≤≥<>]|通过率|成功率|阈值|100%|"
    r"输入样例|预期输出|逐项一致|断言|测试用例")


def _issue(rows: list[dict[str, Any]], issue_type: str, message: str, *,
           requirement_ids: list[str] | None = None,
           constraint_ids: list[str] | None = None,
           fix_hint: str = "") -> None:
    rows.append({
        "id": f"AUD-{len(rows) + 1:02d}",
        "type": issue_type,
        "label": TYPE_LABEL[issue_type],
        "severity": TYPE_SEVERITY[issue_type],
        "message": message,
        "requirement_ids": requirement_ids or [],
        "constraint_ids": constraint_ids or [],
        "fix_hint": fix_hint,
        "status": "open",
    })


def audit_spec(spec: Spec, snapshot: Snapshot) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    modules = {module_id for row in spec.modules for module_id in [row["id"]]}
    mapped = {row["requirement_id"] for row in spec.mapping}
    accepted = {row["requirement_id"] for row in spec.acceptance}

    if spec.prd_ref is not None:
        from .prd import acceptance_rows, journeys, prd_ref
        from .ai_srs import case_is_concrete
        import posixpath

        signed = acceptance_rows(snapshot)
        actual = [{key: row.get(key) for key in ("id", "requirement_id", "criterion", "cases", "verify")}
                  for row in spec.acceptance]
        if (snapshot.status != "confirmed" or spec.prd_ref != prd_ref(snapshot)
                or (spec.snapshot_id, spec.snapshot_version, spec.snapshot_hash) !=
                   (snapshot.snapshot_id, snapshot.version, snapshot.hash)
                or actual != signed or not spec.user_journeys
                or spec.user_journeys != journeys(snapshot, signed)
                or any(not case_is_concrete(case) for row in signed for case in row["cases"])):
            _issue(issues, "PRD_INCONSISTENT", "规格与签核时的版本、验收用例或试玩步骤不一致")
        decisions = {row["id"]: row for row in spec.decisions}
        module_index = {row["id"]: row for row in spec.modules}
        for row in signed:
            rid = row["requirement_id"]
            links = [link for link in spec.mapping if link["requirement_id"] == rid]
            if not links or not all(
                    link.get("acceptance_ids") == [row["id"]]
                    and link.get("verification") == [row["verify"]]
                    and link["decision_ids"] and link["module_ids"]
                    and all(rid in decisions.get(did, {}).get("requirement_ids", [])
                            for did in link["decision_ids"])
                    and all(rid in module_index.get(mid, {}).get("requirement_ids", [])
                            and set(link["decision_ids"]) <= set(module_index[mid]["decision_ids"])
                            and f"{row['id']} {row['criterion']}" in module_index[mid]["acceptance_items"]
                            for mid in link["module_ids"]) for link in links):
                _issue(issues, "PRD_INCONSISTENT", f"{rid} 缺少有效的决策、模块或验收引用",
                       requirement_ids=[rid])
        paths = [posixpath.normpath(p.replace("\\", "/")).casefold()
                 for m in spec.modules for p in m["write_paths"]]
        if len(paths) != len(set(paths)) or any(not m["write_paths"] for m in spec.modules):
            _issue(issues, "WRITE_PATH_CONFLICT", "写入路径重复或为空，请为各模块指定唯一文件")

    # 功能清单模式：模块只来自功能，覆盖率按“功能数”计数。
    # 每个功能都必须有需求引用、模块和验收；缺任何一个都按 blocking 报，
    # 不能因为原文需求没有被全部收录就真空通过。
    feature_mode = any(row.get("origin") == "features" for row in spec.decisions)
    covered_decisions = 0
    covered_modules = 0
    covered_acceptance = 0
    coverage_total = 0
    if spec.srs is None and feature_mode:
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
    elif spec.srs is None:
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

    if mapped != snapshot.ids("requirement") and not feature_mode and spec.srs is None:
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
        if spec.srs is not None:
            rules = constraint_rules(text)
            actual = [(rule, row) for row in active_rows if row.get("satisfies") != "declined"
                      for rule in constraint_rules(str(row.get("responsibility")
                                                       or row.get("choice", "")).split("：")[-1])]
            matches = [(required, observed, row) for required in rules
                       for observed, row in actual if observed["subject"] == required["subject"]]
            conflicts = [(required, row) for required, observed, row in matches
                         if observed["polarity"] != required["polarity"]]
            if conflicts:
                for required, row in conflicts[:1]:
                    _issue(issues, "CONSTRAINT_VIOLATION",
                           f"{row['id']} 与 {cid} 的方向相反：{required['subject']}",
                           requirement_ids=row.get("requirement_ids"), constraint_ids=[cid],
                           fix_hint="修正相反的方案描述，保留原约束")
                continue
            verified_rules = {required["subject"] for required, _, _ in matches}
            if rules and all(rule["subject"] in verified_rules for rule in rules):
                verified += 1
                continue
        elif subjects:
            verified += 1
            hit = next(
                ((row, subject) for row in spec.decisions if row["satisfies"] != "declined"
                 for clause in re.split(r"[，。；,;]", row["choice"])
                 if not any(word in clause for word in NEGATIONS) and not forbidden_subjects(clause)
                 for subject in subjects if shares_topic(subject, clause)),
                None,
            )
            if hit:
                decision, subject = hit
                _issue(issues, "CONSTRAINT_VIOLATION",
                       f"{decision['id']} 包含被约束排除的内容：{subject}",
                       requirement_ids=decision["requirement_ids"],
                       constraint_ids=[cid],
                       fix_hint="删除相关模块，或由人确认放宽该约束")
            continue
        _issue(issues, "CONSTRAINT_UNVERIFIED", f"{cid}「{text}」没有核对方式",
               constraint_ids=[cid], fix_hint="写明如何验证该约束")

    measurable = 0
    for row in spec.acceptance:
        if spec.srs is not None or spec.prd_ref is not None:
            from .ai_srs import case_is_concrete
            if row.get("cases") and all(case_is_concrete(case) for case in row["cases"]):
                measurable += 1
                continue
        elif MEASURABLE.search(row["criterion"]):
            measurable += 1
            continue
        _issue(issues, "ACCEPTANCE_NOT_MEASURABLE",
               f"{row['id']} 的验收条件缺少可度量口径：{row['criterion']}",
               requirement_ids=[row["requirement_id"]],
               fix_hint="补充具体验收输入、预期结果与判定方式")

    for non_goal in spec.non_goals:
        choice = str(non_goal.get("choice", ""))
        if choice and choice in active_text:
            _issue(issues, "NON_GOAL_OVERLAP",
                   f"非目标「{non_goal['item']}」仍出现在方案中",
                   requirement_ids=non_goal.get("requirement_ids", []),
                   fix_hint="从模块职责或决策中移除该内容")

    coverage = {"requirements": coverage_total, "with_decision": covered_decisions,
                "with_module": covered_modules, "with_acceptance": covered_acceptance}
    quality_checks = {}
    if spec.srs is not None:
        from .ai_srs import assess
        coverage, quality = assess(spec, snapshot, issues, _issue)
        quality_checks["quality"] = quality

    counts = {
        "blocking": sum(1 for row in issues if row["severity"] == "blocking"),
        "major": sum(1 for row in issues if row["severity"] == "major"),
        "minor": sum(1 for row in issues if row["severity"] == "minor"),
    }
    counts["total"] = len(issues)
    return {
        "spec_ref": {"spec_id": spec.spec_id, "version": spec.version,
                     "hash": spec.hash},
        "snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                         "version": snapshot.version, "hash": snapshot.hash},
        "issues": issues,
        "counts": counts,
        "passed": counts["blocking"] == 0,
        "checks": {
            "coverage": coverage,
            "constraints": {"total": len(snapshot.constraints), "verified": verified},
            "acceptance": {"total": len(spec.acceptance), "measurable": measurable},
            **quality_checks,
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
