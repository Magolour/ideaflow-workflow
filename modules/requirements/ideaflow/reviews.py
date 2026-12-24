"""逐份评审：一次只给一份草案，评完 A 再评 B，禁止横向参照。

三维评分只用来暴露取舍，不用来替人选择：
- 价值：有多少需求被完整满足；
- 可行性：是否守住期限与禁止项；
- 成本：投入相对期限的比例。

评审的分歧进入 `disagreements`，无法在评审阶段解决的问题进入 `open_items`，
交给整合与人工确认处理。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .constraints import deadline_days
from .drafts import SATISFIES_LABEL, Draft
from .snapshot import Snapshot

CRITERIA = (
    {"key": "value", "label": "价值", "reviewer": "产品评审", "weight": 0.40},
    {"key": "feasibility", "label": "可行性", "reviewer": "技术评审", "weight": 0.35},
    {"key": "cost", "label": "成本", "reviewer": "交付评审", "weight": 0.25},
)
SEVERITY_LABEL = {"blocking": "阻断", "major": "重要", "minor": "一般"}
REVIEW_PROTOCOL_VERSION = "review-v2"


def _deadline(snapshot: Snapshot) -> int | None:
    values = [deadline_days(item["text"]) for item in snapshot.constraints]
    values = [value for value in values if value]
    return min(values) if values else None


def review_context(snapshot: Snapshot, draft: Draft) -> dict[str, Any]:
    """评审上下文：只有快照、这一份草案和评分口径，没有另一份草案。"""
    return {
        "snapshot": {
            "snapshot_id": snapshot.snapshot_id,
            "version": snapshot.version,
            "hash": snapshot.hash,
            "items": [{key: item[key] for key in ("id", "type", "text", "priority")}
                      for item in snapshot.items],
        },
        "draft": draft.to_json(),
        "criteria": [dict(row) for row in CRITERIA],
        "rules": ["一次只评一份草案", "每条分歧必须指向草案中的决定或主张"],
    }


def _score(draft: Draft, snapshot: Snapshot) -> dict[str, Any]:
    requirements = snapshot.requirements
    full = [row for row in draft.decisions if row["satisfies"] == "full"]
    value = round(1 + 4 * len(full) / max(1, len(requirements)), 1)

    deadline = _deadline(snapshot)
    conflicts = [row for row in draft.constraints_checked if not row["complies"]]
    if deadline and draft.commit_days > deadline:
        feasibility = 1.0 if draft.commit_days > deadline * 1.3 else 2.0
    elif conflicts:
        feasibility = 3.0
    else:
        feasibility = 5.0

    if deadline:
        ratio = draft.commit_days / deadline
        if ratio <= 0.7:
            cost = 5.0
        elif ratio <= 0.85:
            cost = 4.0
        elif ratio <= 1.0:
            cost = 3.0
        elif ratio <= 1.3:
            cost = 2.0
        else:
            cost = 1.0
    else:
        cost = 3.0

    return {"value": value, "feasibility": feasibility, "cost": cost,
            "deadline_days": deadline, "conflicts": len(conflicts),
            "full": len(full), "total": len(requirements)}


def _criteria_rows(draft: Draft, scores: dict[str, Any]) -> list[dict[str, Any]]:
    third = draft.claims[2]["id"] if len(draft.claims) > 2 else None
    declined = [row for row in draft.decisions if row["satisfies"] != "full"]
    rows = []
    for criterion in CRITERIA:
        key = criterion["key"]
        if key == "value":
            if declined:
                reason = (f"{scores['total']} 条需求中 {scores['full']} 条完全满足，"
                          f"{declined[0]['scope']} 被降级为"
                          f"{SATISFIES_LABEL[declined[0]['satisfies']]}")
            else:
                reason = f"{scores['total']} 条需求全部完全满足"
        elif key == "feasibility":
            if scores["deadline_days"] and draft.commit_days > scores["deadline_days"]:
                reason = (f"承诺 {draft.commit_days} 天，超出 "
                          f"{scores['deadline_days']} 天期限；另有 "
                          f"{scores['conflicts']} 处约束冲突")
            else:
                reason = (f"承诺 {draft.commit_days} 天，在 {scores['deadline_days']} 天期限内，"
                          f"无约束冲突" if scores["deadline_days"]
                          else f"承诺 {draft.commit_days} 天，约束信息不足")
        else:
            if scores["deadline_days"]:
                ratio = draft.commit_days / scores["deadline_days"]
                reason = f"投入占期限 {ratio:.0%}，{'留有余量' if ratio <= 1 else '已经超期'}"
            else:
                reason = "缺少期限约束，按经验值评估"
        row = {"key": key, "label": criterion["label"], "reviewer": criterion["reviewer"],
               "weight": criterion["weight"], "score": scores[key], "reason": reason}
        if third and key != "value":
            row["claim_ids"] = [third]
        if key == "value":
            row["claim_ids"] = [draft.claims[1]["id"]] if len(draft.claims) > 1 else []
        rows.append(row)
    return rows


def _design_disagreements(draft: Draft, snapshot: Snapshot,
                          start: int = 0) -> list[dict[str, Any]]:
    """草案工程设计的统一检查入口；与最终规格审计共用同一转换与规则。"""
    from .drafts import design_contract_problems

    rows: list[dict[str, Any]] = []
    for index, item in enumerate(design_contract_problems(draft, snapshot), 1):
        row = {
            "id": f"DIS-{draft.group}-{start + index:02d}",
            "draft": draft.draft_id,
            "requirement_ids": list(item.get("requirement_ids") or []),
            "claim_id": "",
            "reviewer": "技术评审",
            "severity": item.get("severity") or "blocking",
            "issue": str(item.get("issue") or ""),
            "design_issue": True,
            "scope": item.get("scope") or "design",
        }
        if item.get("module_ids"):
            row["module_ids"] = list(item.get("module_ids") or [])
        if item.get("type"):
            row["type"] = item.get("type")
        for key in ("fix_hint", "allowed_resolutions", "cycle", "cycle_edges",
                    "via_resources", "target", "target_modules", "required_interface",
                    "existing_pages", "required_detail", "evidence"):
            if item.get(key) not in (None, "", [], {}):
                row[key] = deepcopy(item[key])
        rows.append(row)
    return rows


def _disagreements(draft: Draft, snapshot: Snapshot | None = None) -> list[dict[str, Any]]:
    rows = []
    for decision in draft.decisions:
        if decision["satisfies"] == "full":
            continue
        rows.append({
            "id": f"DIS-{draft.group}-{len(rows) + 1:02d}",
            "draft": draft.draft_id,
            "requirement_ids": decision["requirement_ids"],
            "claim_id": next((claim["id"] for claim in draft.claims
                              if set(claim.get("requirement_ids", [])) &
                              set(decision["requirement_ids"])), ""),
            "reviewer": "产品评审",
            "severity": "blocking" if decision["satisfies"] == "declined" else "major",
            "issue": (f"需求「{decision['scope']}」未被完全满足：{decision['choice']}"),
        })
    for check in draft.constraints_checked:
        if check["complies"]:
            continue
        rows.append({
            "id": f"DIS-{draft.group}-{len(rows) + 1:02d}",
            "draft": draft.draft_id,
            "requirement_ids": [],
            "constraint_ids": [check["constraint_id"]],
            "claim_id": next((claim["id"] for claim in draft.claims
                              if check["constraint_id"] in claim.get("constraint_ids", [])), ""),
            "reviewer": "技术评审",
            "severity": "blocking",
            "issue": check["note"],
        })
    if snapshot is not None:
        rows.extend(_design_disagreements(draft, snapshot, start=len(rows)))
    return rows


def review_draft(snapshot: Snapshot, draft: Draft) -> dict[str, Any]:
    """评审一份草案；函数只接触这一份草案。"""
    context = review_context(snapshot, draft)
    scores = _score(draft, snapshot)
    disagreements = _disagreements(draft, snapshot)
    design_blocking = sum(1 for row in disagreements
                          if row.get("design_issue") and row.get("severity") == "blocking")
    if design_blocking:
        scores["feasibility"] = max(1.0, round(scores["feasibility"] - 2.0 * design_blocking, 1))
    criteria = _criteria_rows(draft, scores)
    weighted = round(sum(row["score"] * row["weight"] for row in criteria), 2)

    open_items = []
    for row in disagreements:
        if row["severity"] != "blocking":
            continue
        if row.get("design_issue"):
            question = f"设计方案缺口待补齐：{row['issue']}"
        elif row["requirement_ids"]:
            item = next(item for item in snapshot.items
                        if item["id"] == row["requirement_ids"][0])
            question = f"首版是否必须支持「{item['text']}」？如果不支持，需要谁确认范围？"
        else:
            constraint_id = row["constraint_ids"][0]
            item = snapshot.by_id(constraint_id)
            question = f"是否放宽约束「{item['text']}」以保留当前方案？"
        open_items.append({
            "id": f"OPEN-{draft.group}-{len(open_items) + 1:02d}",
            "draft": draft.draft_id,
            "question": question,
            "impact": row["requirement_ids"] or row.get("constraint_ids", []),
            "blocking": True,
            "origin": "design" if row.get("design_issue") else "review",
            "candidates": [{"draft": draft.draft_id, "choice": row["issue"],
                            "cost_days": draft.commit_days}],
            "resolution": None,
        })

    # 新流程所有草案都必须具备可交接工程设计；不得因没有 design 而绕过资格门禁。
    eligibility_blockers = [
        row for row in disagreements
        if row.get("design_issue") and row.get("severity") == "blocking"
    ]
    design_tasks = []
    for row in eligibility_blockers:
        task = {
            "draft_id": draft.draft_id, "group": draft.group,
            "type": row.get("type") or "",
            "scope": row.get("scope") or "design",
            "issue": row.get("issue") or "",
            "requirement_ids": list(row.get("requirement_ids") or []),
        }
        for key in ("module_ids", "fix_hint", "allowed_resolutions", "cycle",
                    "cycle_edges", "via_resources", "target", "target_modules",
                    "required_interface", "existing_pages", "required_detail", "evidence"):
            if row.get(key) not in (None, "", [], {}):
                task[key] = deepcopy(row[key])
        design_tasks.append(task)
    return {
        "draft_id": draft.draft_id,
        "group": draft.group,
        "context_keys": sorted(context),
        "scores": scores,
        "criteria": criteria,
        "weighted": weighted,
        "eligible": not eligibility_blockers,
        "eligibility_blockers": eligibility_blockers,
        "design_repair_tasks": design_tasks,
        "disagreements": disagreements,
        "open_items": open_items,
        "summary": (f"{draft.group_name}：价值 {scores['value']} ｜ "
                    f"可行 {scores['feasibility']} ｜ 成本 {scores['cost']} ｜ "
                    f"加权 {weighted}"),
    }


def review_all(snapshot: Snapshot, drafts: dict[str, Draft]) -> dict[str, Any]:
    """分别评审草案；先排除有阻断性设计缺陷的方案，再在合格方案中比较分数。"""
    reviews = {draft.draft_id: review_draft(snapshot, drafts[group])
               for group, draft in sorted(drafts.items())}
    eligible = [row for row in reviews.values() if row.get("eligible", True)]
    ineligible = [row for row in reviews.values() if not row.get("eligible", True)]
    design_repair_tasks = [
        task for review in reviews.values()
        for task in review.get("design_repair_tasks") or []
    ]
    ranking = sorted(eligible,
                     key=lambda row: (-row["weighted"], row["scores"]["conflicts"]))
    base = ranking[0] if ranking else None
    other = ranking[1] if len(ranking) > 1 else None
    if base is not None:
        reason = f"{base['draft_id']} 加权 {base['weighted']}"
        if other:
            reason += f"，高于 {other['draft_id']} 的 {other['weighted']}"
        if ineligible:
            reason += "；已排除存在阻断性设计缺陷的方案：" + "、".join(
                row["draft_id"] for row in ineligible)
        verdict = {
            "base_draft": base["draft_id"], "weighted": base["weighted"],
            "reason": reason, "eligible": True,
            "eligible_drafts": [row["draft_id"] for row in ranking],
            "ineligible_drafts": [row["draft_id"] for row in ineligible],
        }
    else:
        details = []
        for row in ineligible:
            blockers = "; ".join(str(item.get("issue") or "")
                                 for item in row.get("eligibility_blockers") or [])[:300]
            details.append(f"{row['draft_id']}：{blockers or '存在阻断性设计缺陷'}")
        verdict = {
            "base_draft": None, "weighted": None, "eligible": False,
            "reason": "全部方案存在阻断性设计缺陷，不能选择基线；需要定向修订："
                      + "；".join(details),
            "eligible_drafts": [],
            "ineligible_drafts": [row["draft_id"] for row in ineligible],
            "design_repair_tasks": design_repair_tasks,
        }

    open_items = []
    seen: set[str] = set()
    for review in reviews.values():
        for item in review["open_items"]:
            key = item["question"]
            if key in seen:
                continue
            seen.add(key)
            open_items.append({**item, "id": f"OPEN-{len(open_items) + 1:02d}",
                               "origin": "review"})

    draft_bindings = {
        draft.draft_id: {
            "hash": draft.hash,
            "snapshot_ref": {"snapshot_id": draft.snapshot_id,
                             "version": draft.snapshot_version,
                             "hash": draft.snapshot_hash},
            "features_fingerprint": draft.features_fingerprint,
            "protocol_version": draft.protocol_version,
        } for draft in drafts.values()
    }
    return {
        "snapshot_ref": {"snapshot_id": snapshot.snapshot_id,
                         "version": snapshot.version, "hash": snapshot.hash},
        "protocol_version": REVIEW_PROTOCOL_VERSION,
        "draft_bindings": draft_bindings,
        "criteria": [dict(row) for row in CRITERIA],
        "drafts": reviews,
        "design_repair_tasks": design_repair_tasks,
        "ranking": [{"draft_id": row["draft_id"], "weighted": row["weighted"]}
                    for row in ranking],
        "verdict": verdict,
        "open_items": open_items,
    }



def reviews_binding_problems(reviews: Any, race: Any, snapshot: Snapshot) -> list[str]:
    """核对评审确实绑定当前快照、协议、功能指纹和实际草案内容。"""
    if not isinstance(reviews, dict):
        return ["评审记录不是对象"]
    problems: list[str] = []
    ref = reviews.get("snapshot_ref") if isinstance(reviews.get("snapshot_ref"), dict) else {}
    if (str(ref.get("snapshot_id") or "") != str(snapshot.snapshot_id)
            or int(ref.get("version") or 0) != int(snapshot.version)
            or str(ref.get("hash") or "") != snapshot.hash):
        problems.append("评审绑定的需求快照与当前快照不一致")
    if str(reviews.get("protocol_version") or "") != REVIEW_PROTOCOL_VERSION:
        problems.append("评审协议版本与当前规则不一致，需要重新评审")
    bindings = reviews.get("draft_bindings") if isinstance(reviews.get("draft_bindings"), dict) else {}
    for group, draft in sorted(getattr(race, "drafts", {}).items()):
        binding = bindings.get(draft.draft_id)
        if not isinstance(binding, dict):
            problems.append(f"评审缺少 {draft.draft_id} 的内容绑定")
            continue
        if str(binding.get("hash") or "") != draft.hash:
            problems.append(f"评审绑定的 {draft.draft_id} 内容哈希已变化")
        if str(binding.get("features_fingerprint") or "") != draft.features_fingerprint:
            problems.append(f"评审绑定的 {draft.draft_id} 功能清单指纹已变化")
        if str(binding.get("protocol_version") or "") != draft.protocol_version:
            problems.append(f"评审绑定的 {draft.draft_id} 协议版本已变化")
        dref = binding.get("snapshot_ref") if isinstance(binding.get("snapshot_ref"), dict) else {}
        if (str(dref.get("snapshot_id") or "") != str(snapshot.snapshot_id)
                or int(dref.get("version") or 0) != int(snapshot.version)
                or str(dref.get("hash") or "") != snapshot.hash):
            problems.append(f"评审绑定的 {draft.draft_id} 快照已失效")
    return problems
