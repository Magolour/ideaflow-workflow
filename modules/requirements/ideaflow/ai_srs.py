"""AI-SRS 的需求清单与可复现放行指标。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .constraints import constraint_rules, scope_rule


def requirement_catalog(snapshot) -> dict[str, Any]:
    requirements = []
    for row in snapshot.items:
        if row["type"] not in {"requirement", "constraint"}:
            continue
        item = {key: row[key] for key in ("id", "type", "text", "priority", "source")}
        item["status"] = row.get("status", "active")
        if item["status"] == "superseded":
            item["superseded_by"] = row["superseded_by"]
        if item["type"] == "constraint":
            item["rules"] = constraint_rules(row["text"])
        requirements.append(item)
    return {"profile": "ai-srs/v1", "requirements": requirements}


def case_is_concrete(case: dict) -> bool:
    if not isinstance(case, dict):
        return False
    placeholders = {"示例", "正常输入", "合法输入", "非法输入", "预期结果", "预期输出",
                    "正确结果", "报错", "通过", "符合预期", "待定", "tbd", "n/a", "{payload}",
                    "正常", "正常运行", "正常工作", "正常使用", "可以使用", "成功", "正确",
                    "操作", "可观察结果", "具体输入", "输出正确", "体验良好", "功能正常"}
    return all(isinstance(case.get(key), str) and case[key].strip()
               and case[key].strip().casefold() not in placeholders for key in ("input", "expected"))


def interface_is_concrete(interface: dict) -> bool:
    if not isinstance(interface, dict):
        return False
    placeholders = {"payload", "input", "output", "data", "result", "result|error", "tbd", "待定",
                    "输入参数", "输出结果"}
    def term(value):
        return re.sub(r"[\s{}]", "", str(value or "")).casefold()
    return (all(term(interface.get(field)) for field in ("name", "caller", "input", "output"))
            and not re.fullmatch(r"handle\d+|handle|process\d+", term(interface["name"]))
            and all(term(interface[field]) not in placeholders for field in ("input", "output")))


def assess(spec, snapshot, issues, report_issue):
    """检查实际引用关系，而不是通过功能数或同名项推断需求有覆盖。"""
    active = {row["id"]: row for row in spec.srs["requirements"] if row["status"] == "active"}
    requirements = {ref for ref, row in active.items() if row["type"] == "requirement"}
    retired = {row["id"] for row in spec.srs["requirements"] if row["status"] == "superseded"}
    decisions = {row["id"]: row for row in spec.decisions}
    modules = {row["id"]: row for row in spec.modules}
    mapped = defaultdict(list)
    accepted = defaultdict(list)
    for row in spec.mapping:
        mapped[row["requirement_id"]].append(row)
    for row in spec.acceptance:
        accepted[row["requirement_id"]].append(row)

    def issue(code, message, refs=()):
        report_issue(issues, code, message, requirement_ids=list(refs))

    coverage = {"requirements": len(requirements), "with_decision": 0, "with_module": 0,
                "with_acceptance": 0}
    for ref in sorted(requirements):
        linked = [d for d in decisions.values() if ref in d["requirement_ids"]]
        full = {d["id"] for d in linked if d["satisfies"] == "full"}
        traced = {(did, mid) for link in mapped[ref] for did in link["decision_ids"]
                  for mid in link["module_ids"] if did in full and mid in modules
                  and did in modules[mid]["decision_ids"] and ref in modules[mid]["requirement_ids"]}
        implemented = {mid for _, mid in traced}
        cases = [a for a in accepted[ref] if a.get("module_id") in implemented
                 and a.get("verify", "").strip() and a.get("cases")
                 and all(case_is_concrete(case)
                         and any(case["input"] in clause and case["expected"] in clause
                                 for clause in modules[a["module_id"]]["acceptance_items"])
                         for case in a["cases"])]
        for key, ok, code, message in (
            ("with_decision", bool(full), "COVERAGE_MISSING_DECISION", "没有完全满足它的决策"),
            ("with_module", bool(traced), "COVERAGE_MISSING_MODULE", "没有与决策一致的模块映射"),
            ("with_acceptance", bool(cases), "COVERAGE_MISSING_ACCEPTANCE", "缺少对应模块的具体输入及预期结果"),
        ):
            if ok:
                coverage[key] += 1
            else:
                issue(code, f"{ref} {message}", [ref])

    dangling = {ref for row in spec.modules + spec.decisions for ref in row["requirement_ids"]
                if ref not in requirements}
    dangling |= (set(mapped) | set(accepted)) - requirements
    catalog_ok = spec.srs == requirement_catalog(snapshot)
    invalid_mapping = [r["requirement_id"] for r in spec.mapping
                       if any(mid not in modules for mid in r["module_ids"])
                       or any(did not in decisions for did in r["decision_ids"])]
    if not catalog_ok or dangling or invalid_mapping:
        issue("SRS_TRACE_INCONSISTENT", "需求清单与快照不符，或引用了未生效需求",
              sorted(dangling | set(invalid_mapping)))
    if not requirements:
        issue("SRS_TRACE_INCONSISTENT", "规格没有可交付的有效功能需求")

    by_subject = defaultdict(lambda: defaultdict(set))
    for ref, row in active.items():
        rules = row.get("rules", [])
        if row["type"] == "requirement" and (rule := scope_rule(row["text"])):
            rules = [rule]
        for rule in rules:
            by_subject[rule["subject"]][rule["polarity"]].add(ref)
    for subject, polarity in by_subject.items():
        if polarity["negative"] and polarity["positive"]:
            issue("SRS_REQUIREMENT_CONTRADICTION", f"有效条款同时要求和禁止「{subject}」",
                  sorted(polarity["negative"] | polarity["positive"]))
    replacements = {row["id"]: row.get("superseded_by") for row in spec.srs["requirements"]
                    if row["id"] in retired}
    orphaned_history = []
    for start in replacements:
        current, visited = start, set()
        while current in replacements and current not in visited:
            visited.add(current)
            current = replacements[current]
        if current not in active:
            orphaned_history.append(start)
    if orphaned_history:
        issue("SRS_TRACE_INCONSISTENT", "被替代需求的后继编号无效", orphaned_history)

    good_interfaces = [module for module in spec.modules if module.get("interfaces")
                       and all(interface_is_concrete(i) for i in module["interfaces"])]
    for mid in sorted(set(modules) - {row["id"] for row in good_interfaces}):
        issue("SRS_INTERFACE_PLACEHOLDER", f"{mid} 需要明确调用方、真实接口、输入和输出",
              modules[mid]["requirement_ids"])
    for row in spec.blocking_open_items:
        issue("SRS_OPEN_BLOCKER", f"{row['id']} 未解决：{row['question']}")

    def ratio(numerator, denominator):
        return round(100 * numerator / denominator, 2) if denominator else 100.0

    def by_issues(*codes):
        return 0 if any(row["type"] in codes for row in issues) else 100

    constraints = [row for row in active.values() if row["type"] == "constraint"]
    unverified = {ref for row in issues if row["type"] == "CONSTRAINT_UNVERIFIED"
                  for ref in row["constraint_ids"]}
    total = len(requirements)
    scores = [
        ("需求到决策", ratio(coverage["with_decision"], total) if total else 0),
        ("需求到模块", ratio(coverage["with_module"], total) if total else 0),
        ("需求到验收", ratio(coverage["with_acceptance"], total) if total else 0),
        ("一致性与状态", by_issues("SRS_REQUIREMENT_CONTRADICTION", "SRS_TRACE_INCONSISTENT")),
        ("接口可实现性", ratio(len(good_interfaces), len(modules)) if modules else 0),
        ("约束可验证性", ratio(sum(row["id"] not in unverified for row in constraints),
                             len(constraints))),
        ("约束遵守", by_issues("CONSTRAINT_VIOLATION", "CONSTRAINT_CONFLICT")),
        ("来源与决策依据", ratio(
            sum(bool(row.get("source", {}).get("section")) for row in active.values())
            + sum(bool(d.get("reason", "").strip() and d.get("draft_ids")) for d in spec.decisions),
            len(active) + len(spec.decisions))),
        ("估算完整性", ratio(sum(isinstance(m.get("estimate_days"), (int, float))
                                  for m in spec.modules), len(modules))),
        ("阻断闭合", by_issues("SRS_OPEN_BLOCKER")),
    ]
    dimensions = {f"Q-{index:02d}": {"name": name, "score": score}
                  for index, (name, score) in enumerate(scores, 1)}
    overall = round(sum(score for _, score in scores) / len(scores), 2)
    below = [key for key, row in dimensions.items() if row["score"] < 60]
    if overall < 80 or below:
        issue("SRS_QUALITY_BELOW_THRESHOLD",
              f"综合分 {overall:g}/100（最低 80），低于 60 的维度：{'、'.join(below) or '无'}")
    return coverage, {"score": overall, "dimensions": dimensions, "minimum_score": 80,
                      "minimum_dimension_score": 60, "below_minimum": below}
