"""规格修订：把自审查的问题转成可核对的改动，并在改完后重新审查。

修订不是静默改数字：每一步都记录改前、改后、原因和复核结果，
形成「发现问题 → 修订 → 复核」的完整记录，供人工确认或追责。
"""

from __future__ import annotations

from copy import deepcopy
import re
from pathlib import Path
from typing import Any

from .audit import audit_spec
from .constraints import deadline_days
from .contracts import ContractError
from .drafts import SATISFIES
from .snapshot import Snapshot
from .spec import VALUE_ORDER, Spec, effort_for, feature_of
from .storage import now_iso, write_json

SIMPLIFY = {
    "发布": "只保留书名、价格与联系方式三个字段，去掉图片与草稿",
    "搜索": "只做书名精确匹配，去掉标签与排序",
    "支付": "只记录成交状态，不做在线支付流程",
    "收藏": "只在列表页记录收藏，不做收藏夹页面",
    "评价": "只记录一次评分，不做申诉与信用分",
    "自提": "只记录约见时间，不做地图与自提点",
}


def _fingerprint(issue: dict[str, Any]) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    return (issue["type"], tuple(sorted(issue["requirement_ids"])),
            tuple(sorted(issue["constraint_ids"])))


def _find_decision(spec: Spec, reference: str) -> dict[str, Any]:
    for decision in spec.decisions:
        if decision["id"] == reference:
            return decision
    for decision in spec.decisions:
        if reference in decision["requirement_ids"]:
            return decision
    raise ContractError("UNKNOWN_REQUIREMENT", f"规格里没有需求 {reference}",
                        "requirement_id")


def apply_revision(spec: Spec, snapshot: Snapshot, audit: dict[str, Any],
                   operations: list[dict[str, Any]], *, reason: str,
                   actor: str = "auto-revision",
                   issue_ids: list[str] | None = None) -> tuple[Spec, dict[str, Any]]:
    """应用一组修订并重审；返回新版本与修订记录。"""
    if not operations:
        raise ContractError("NO_OPERATION", "修订至少需要一步操作", "operations")
    if not reason.strip():
        raise ContractError("MISSING_REASON", "修订必须写明原因", "reason")

    target_ids = issue_ids if issue_ids is not None else [
        row["id"] for row in audit["issues"] if row["severity"] == "blocking"]
    known_issues = {row["id"]: row for row in audit["issues"]}
    unknown = [issue_id for issue_id in target_ids if issue_id not in known_issues]
    if unknown:
        raise ContractError("UNKNOWN_ISSUE", f"审查记录里没有问题 {unknown[0]}", "issue_ids")

    revised = deepcopy(spec)
    changes: list[dict[str, Any]] = []
    for index, op in enumerate(operations):
        path = f"operations[{index}]"
        kind = op.get("op")
        if kind == "update_decision":
            reference = str(op.get("decision_id") or op.get("requirement_id") or "")
            decision = _find_decision(revised, reference)
            before = {"choice": decision["choice"],
                      "cost_days": decision["cost_days"],
                      "satisfies": decision["satisfies"]}
            choice = str(op.get("choice", decision["choice"])).strip()
            if not choice:
                raise ContractError("EMPTY_TEXT", "方案描述不能为空", f"{path}.choice")
            cost = float(op.get("cost_days", decision["cost_days"]))
            if cost <= 0:
                raise ContractError("INVALID_FIELD", "成本必须大于 0", f"{path}.cost_days")
            satisfies = op.get("satisfies", decision["satisfies"])
            if satisfies not in SATISFIES:
                raise ContractError("INVALID_ENUM", "满足程度取值不合法",
                                    f"{path}.satisfies")
            decision.update({
                "choice": choice, "cost_days": cost, "satisfies": satisfies,
                "needs_human": satisfies != "full",
                "reason": str(op.get("reason", decision["reason"])),
            })
            decision_id = decision["id"]
            requirement_id = decision["requirement_ids"][0]
            for module in revised.modules:
                if (decision_id in (module.get("decision_ids") or [])
                        or (not module.get("decision_ids")
                            and requirement_id in module["requirement_ids"])):
                    module["responsibility"] = choice
                    module["estimate_days"] = cost
            position = revised.decisions.index(decision)
            row = (revised.acceptance[position]
                   if position < len(revised.acceptance) else None)
            if row is not None and ("criterion" in op or "verify" in op):
                if "criterion" in op:
                    row["criterion"] = str(op["criterion"]).strip() or row["criterion"]
                if "verify" in op:
                    row["verify"] = str(op["verify"]).strip() or row["verify"]
            changes.append({"op": kind, "decision_id": decision_id,
                            "requirement_id": requirement_id,
                            "before": before,
                            "after": {"choice": choice, "cost_days": cost,
                                      "satisfies": satisfies}})
        elif kind == "update_acceptance":
            reference = str(op.get("decision_id") or op.get("requirement_id") or "")
            decision = _find_decision(revised, reference)
            position = revised.decisions.index(decision)
            row = (revised.acceptance[position]
                   if position < len(revised.acceptance) else None)
            if row is None:
                raise ContractError("UNKNOWN_ACCEPTANCE",
                                    f"{reference} 没有验收条件", f"{path}.requirement_id")
            before = {"criterion": row["criterion"], "verify": row["verify"]}
            row["criterion"] = str(op.get("criterion", row["criterion"])).strip()
            row["verify"] = str(op.get("verify", row["verify"])).strip()
            changes.append({"op": kind, "decision_id": decision["id"],
                            "requirement_id": decision["requirement_ids"][0],
                            "before": before,
                            "after": {"criterion": row["criterion"], "verify": row["verify"]}})
        else:
            raise ContractError("INVALID_OP", f"不支持的修订操作 {kind}", path)

    revised.effort = effort_for(revised.modules)
    before_version, before_hash = spec.version, spec.hash
    before_days = spec.effort["commit_days"]
    revised.version = spec.version + 1
    revised.status = "draft"
    revised.created_at = now_iso()

    if revised.content_fingerprint == spec.content_fingerprint:
        raise ContractError("NO_CHANGE", "修订前后规格内容一致", "operations")

    recheck = audit_spec(revised, snapshot)
    new_fingerprints = {_fingerprint(row) for row in recheck["issues"]}
    resolved = [row["id"] for row in audit["issues"]
                if row["id"] in target_ids and _fingerprint(row) not in new_fingerprints]

    record = {
        "id": f"REV-{len(spec.revisions) + 1:03d}",
        "issue_ids": list(target_ids),
        "issue_types": sorted({known_issues[issue_id]["type"] for issue_id in target_ids}),
        "reason": reason.strip(),
        "actor": actor,
        "at": now_iso(),
        "before": {"version": before_version, "hash": before_hash,
                   "commit_days": before_days},
        "after": {"version": revised.version, "hash": revised.hash,
                  "commit_days": revised.effort["commit_days"]},
        "changes": changes,
        "recheck": {
            "passed": recheck["passed"],
            "resolved": resolved,
            "remaining": [{"id": row["id"], "type": row["type"],
                           "label": row["label"], "severity": row["severity"]}
                          for row in recheck["issues"]],
            "verified_at": now_iso(),
        },
    }
    revised.revisions = [*spec.revisions, record]
    return revised, record


def scope_revision(spec: Spec, snapshot: Snapshot,
                   audit: dict[str, Any]) -> tuple[Spec, dict[str, Any], list[dict[str, Any]]]:
    """针对期限冲突做一次确定性的范围裁剪：从价值最低的模块开始简化。"""
    conflicts = [row for row in audit["issues"] if row["type"] == "CONSTRAINT_CONFLICT"]
    if not conflicts:
        raise ContractError("NO_AUTO_FIX", "当前没有可自动修订的期限冲突", "issues")

    deadline = next((value for value in
                     (deadline_days(item["text"]) for item in snapshot.constraints)
                     if value), None)
    if not deadline:
        raise ContractError("NO_AUTO_FIX", "找不到期限约束，无法计算裁剪量", "issues")

    target = spec.effort["commit_days"] - deadline + 0.3

    def value_rank(module: dict[str, Any]) -> int:
        feature = feature_of(module["name"]) or feature_of(module["responsibility"])
        return VALUE_ORDER.index(feature) if feature in VALUE_ORDER else 9

    def estimate_value(module: dict[str, Any]) -> float:
        value = module.get("estimate_days")
        return float(value) if isinstance(value, (int, float)) else 0.0

    # 价值越低越先裁剪：收藏、评价、自提在前，搜索最后
    ordered = sorted(spec.modules, key=lambda module: (-value_rank(module),
                                                       -estimate_value(module)))

    operations: list[dict[str, Any]] = []
    names: list[str] = []
    for module in ordered:
        if target <= 0:
            break
        estimate = module.get("estimate_days")
        if not isinstance(estimate, (int, float)) or float(estimate) <= 0.6:
            continue
        current = float(estimate)
        refs = [str(item) for item in (module.get("requirement_ids") or [])
                if str(item).startswith("R-")]
        if not refs:
            # 功能退化为 F 编号时没有可裁剪的真实需求，不静默改估算。
            continue
        decision_id = (module.get("decision_ids") or [None])[0]
        decision = _find_decision(spec, str(decision_id or refs[0]))
        requirement_id = decision["requirement_ids"][0]
        new_cost = max(0.5, round(current * 0.5, 1))
        saving = current - new_cost
        feature = feature_of(module["name"]) or feature_of(decision["scope"])
        choice = SIMPLIFY.get(feature, f"{decision['choice']}（首版只做最小实现）")
        operations.append({
            "op": "update_decision", "decision_id": decision["id"],
            "requirement_id": requirement_id,
            "choice": choice, "cost_days": new_cost,
            "reason": f"期限 {deadline} 天：{module['name']} 首版只保留最小实现",
        })
        names.append(f"{module['name']} {current}→{new_cost} 天")
        target -= saving

    if not operations:
        raise ContractError("NO_AUTO_FIX", "所有模块都已压到最小，仍无法满足期限", "issues")

    revised, record = apply_revision(
        spec, snapshot, audit, operations,
        reason=f"期限 {deadline} 天：裁剪 {'、'.join(names)}",
        issue_ids=[row["id"] for row in conflicts])
    return revised, record, operations


REPAIR_CLASSIFICATION = {
    "CONSTRAINT_CONFLICT": "schedule_conflict",
    "CONSTRAINT_VIOLATION": "design_violation",
    "ACCEPTANCE_NOT_MEASURABLE": "spec_gap",
    "DECISION_NO_REASON": "spec_gap",
}


def classify_audit_issue(issue: dict[str, Any]) -> str:
    kind = issue.get("type")
    if kind in REPAIR_CLASSIFICATION:
        return REPAIR_CLASSIFICATION[kind]
    if kind == "REQUIREMENT_OVERRIDDEN":
        return "user_constraint_conflict"
    if kind == "CONSTRAINT_UNCERTAIN":
        return "review_required"
    return "verification_failed"


def auto_repair_spec(spec: Spec, snapshot: Snapshot,
                     audit: dict[str, Any]) -> tuple[Spec, dict[str, Any], str] | None:
    """把可确定的规格缺陷转成定向修订；无法确定或涉及用户硬约束时返回 None。"""
    relevant = [row for row in audit["issues"]
                if row.get("severity") == "blocking" or row.get("type") == "CONSTRAINT_UNCERTAIN"]
    if not relevant:
        return None
    conflict = [row for row in relevant if row["type"] == "CONSTRAINT_CONFLICT"]
    if conflict:
        try:
            revised, record, _ = scope_revision(spec, snapshot, audit)
        except ContractError as error:
            if error.code != "NO_AUTO_FIX":
                raise
        else:
            return revised, record, "schedule_conflict"
    if any(row["type"] == "REQUIREMENT_OVERRIDDEN" for row in relevant):
        return None
    operations: list[dict[str, Any]] = []
    target_ids: list[str] = []
    reasons: list[str] = []
    for issue in relevant:
        if issue["type"] == "CONSTRAINT_VIOLATION":
            evidence = issue.get("evidence") or {}
            decision_id = str(evidence.get("decision_id") or "")
            subject = str(evidence.get("subject") or "")
            decision = next((row for row in spec.decisions if row["id"] == decision_id), None)
            if decision is None or not subject:
                continue
            from .baseline import strip_forbidden_subject
            cleaned = strip_forbidden_subject(decision["choice"], subject)
            if not cleaned or cleaned == decision["choice"]:
                continue
            operations.append({
                "op": "update_decision", "decision_id": decision["id"],
                "requirement_id": decision["requirement_ids"][0] if decision["requirement_ids"] else "",
                "choice": cleaned, "reason": f"移除违反硬约束的内容：{subject}",
            })
            target_ids.append(issue["id"])
            reasons.append(f"移除 {decision['id']} 中与硬约束冲突的内容（{subject}）")
        elif issue["type"] == "ACCEPTANCE_NOT_MEASURABLE":
            requirement_id = next(iter(issue.get("requirement_ids") or []), "")
            decision = next((row for row in spec.decisions
                             if requirement_id in row.get("requirement_ids", [])), None)
            if decision is None:
                continue
            criterion = next((row["criterion"] for row in spec.acceptance
                              if row["requirement_id"] == requirement_id), "")
            if not criterion:
                continue
            measurable = criterion + "；输入样例与预期输出逐项一致"
            operations.append({
                "op": "update_acceptance", "decision_id": decision["id"],
                "requirement_id": requirement_id, "criterion": measurable,
            })
            target_ids.append(issue["id"])
            reasons.append(f"为 {requirement_id} 补充可度量验收口径")
        elif issue["type"] == "DECISION_NO_REASON":
            requirement_id = next(iter(issue.get("requirement_ids") or []), "")
            decision = next((row for row in spec.decisions
                             if requirement_id in row.get("requirement_ids", [])), None)
            if decision is None:
                continue
            operations.append({
                "op": "update_decision", "decision_id": decision["id"],
                "requirement_id": requirement_id, "choice": decision["choice"],
                "reason": "按统一政策补充：优先满足核心流程并可验证",
            })
            target_ids.append(issue["id"])
            reasons.append(f"补充 {decision['id']} 的决策理由")
    if not operations:
        return None
    revised, record = apply_revision(
        spec, snapshot, audit, operations,
        reason="；".join(reasons) or "规格自动修复",
        actor="auto-repair", issue_ids=target_ids)
    return revised, record, classify_audit_issue(next(
        row for row in relevant if row["id"] in target_ids))


def upstream_compliance_problems(spec: Spec, snapshot: Snapshot,
                                 before: Spec | None = None) -> list[str]:
    """规格修订后核对未丢失原有需求覆盖与验收，也未删除核心功能。"""
    problems: list[str] = []
    decisions = {row["requirement_ids"][0]: row for row in spec.decisions
                 if row.get("requirement_ids")}
    acceptances = {row["requirement_id"] for row in spec.acceptance}
    if before is None:
        required_decisions = {row["id"] for row in snapshot.requirements}
        required_acceptances = {row["id"] for row in snapshot.requirements}
        before_acceptance_rows = {}
    else:
        required_decisions = {row["requirement_ids"][0] for row in before.decisions
                              if row.get("requirement_ids")}
        required_acceptances = {row["requirement_id"] for row in before.acceptance}
        before_acceptance_rows = {row["requirement_id"]: row for row in before.acceptance}
    for rid in sorted(required_decisions):
        if rid not in decisions:
            problems.append(f"修订后丢失需求 {rid} 的决策")
    for rid in sorted(required_acceptances):
        if rid not in acceptances:
            problems.append(f"修订后丢失需求 {rid} 的验收条件")
    for row in spec.acceptance:
        old = before_acceptance_rows.get(row.get("requirement_id"))
        if old and old.get("criterion") != row.get("criterion"):
            # 只有原本不可度量的验收可以被补充口径，不能在修订中删除已有可度量断言。
            if re.search(r"\d|输入样例|预期输出|逐项一致|通过率|阈值|≤|≥",
                         str(old.get("criterion") or "")):
                problems.append(f"修订修改了 {row.get('requirement_id')} 原有可度量验收")
    if before is not None and before.delivery_contract != spec.delivery_contract:
        problems.append("修订改动了冻结交付契约")
    if not spec.modules:
        problems.append("修订后没有模块")
    return problems


def save_revisions(spec: Spec, directory: str | Path) -> Path:
    root = Path(directory)
    write_json(root / f"revision.v{spec.version}.json", spec.revisions[-1])
    return write_json(root / "revisions.json", spec.revisions)
