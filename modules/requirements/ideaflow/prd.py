"""独立 PRD：从唯一的结构化需求基线快照生成。

不再为缺少验收的需求生成“打开操作入口”之类的泛化兜底；缺少可判定验收时
直接报错，由需求基线的修订—复核闭环补齐后再发布。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .contracts import ContractError
from .storage import write_text

VERIFY = "依次执行每组输入，逐项比对实际结果与预期结果，任一不符即失败"


def _case_from_acceptance(text: str) -> dict[str, str] | None:
    match = re.search(r"输入\s*[:：]\s*(.+?)\s*(?:→|=>|->)\s*预期\s*[:：]\s*(.+)", text)
    if not match:
        return None
    return {"input": match.group(1).strip(), "expected": match.group(2).strip()}


def acceptance_rows(snapshot: Any) -> list[dict[str, Any]]:
    from .baseline import is_valid_acceptance

    rows = []
    for item in snapshot.requirements:
        values = [str(value).strip() for value in (item.get("acceptance") or []) if str(value).strip()]
        invalid = [value for value in values if not is_valid_acceptance(value)]
        if not values or invalid:
            raise ContractError(
                "PRD_ACCEPTANCE_MISSING",
                f"需求 {item.get('id', '')} 缺少可判定的验收条件：{item.get('text', '')[:40]}",
                f"{item.get('id', '')}.acceptance",
            )
        cases = []
        for value in values:
            case = _case_from_acceptance(value)
            cases.append(case or {
                "input": f"执行需求 {item.get('id', '')}「{item.get('name') or item.get('text', '')}」的验收步骤",
                "expected": value,
            })
        rows.append({
            "id": "ACC-" + item["id"][2:],
            "requirement_id": item["id"],
            "criterion": "；".join(
                f"输入：{case['input']} → 预期：{case['expected']}" for case in cases),
            "cases": cases,
            "verify": VERIFY,
        })
    return rows


def _line(label: str, value: Any) -> str:
    if isinstance(value, (list, tuple)):
        text = "；".join(str(item) for item in value if str(item).strip())
    else:
        text = str(value or "").strip()
    return f"- **{label}**：{text or '未指定'}"


def scope_text(snapshot: Any) -> str:
    lines = ["## 产品目标与范围", ""]
    goal = getattr(snapshot, "raw_text", "").strip().splitlines()
    lines.append(f"产品目标：{getattr(snapshot, 'goal', '') or (goal[0] if goal else '')}")
    lines.append("")
    if getattr(snapshot, "product", None):
        product = snapshot.product
        lines.append(_line("目标用户", product.get("target_users")))
        records = product.get("scenario_records")
        if isinstance(records, list) and records:
            lines.append("- **使用场景**：")
            for record in records:
                if not isinstance(record, dict):
                    continue
                parts = []
                if record.get("actor"):
                    parts.append(f"参与者：{record['actor']}")
                if record.get("trigger"):
                    parts.append(f"触发：{record['trigger']}")
                if record.get("action"):
                    parts.append(f"动作：{record['action']}")
                if record.get("outcome"):
                    parts.append(f"结果：{record['outcome']}")
                if record.get("qualifiers"):
                    parts.append("限定条件：" + "；".join(str(q) for q in record["qualifiers"]))
                if record.get("source_refs"):
                    parts.append("来源：" + "、".join(str(r) for r in record["source_refs"]))
                lines.append(f"  - {record.get('id') or ''} " + "；".join(parts))
        else:
            lines.append(_line("使用场景", product.get("scenarios")))
        lines += [_line("平台与输入", product.get("platform"))]
        contract = product.get("delivery_contract")
        if isinstance(contract, dict) and contract:
            lines += [
                "", "### 交付契约", "",
                _line("交互形态", contract.get("interaction") or contract.get("app_type")),
                _line("交付方式", contract.get("delivery")),
                _line("入口/启动", contract.get("entry")),
                _line("离线运行", "是" if contract.get("offline") else "否"),
                _line("允许后端", "是" if contract.get("allows_backend") else "否"),
                _line("允许网络", "是" if contract.get("allows_network") else "否"),
                _line("必需产物", contract.get("required_artifacts")),
                _line("错误语义", contract.get("error_semantics")),
                _line("契约来源", contract.get("source")),
            ]
        lines.append("")
    else:
        lines += ["目标用户与使用场景以各需求条目的参与者、触发方式与验收条件为准。", ""]
    if getattr(snapshot, "product", None) and snapshot.product.get("decision_table"):
        table = snapshot.product["decision_table"]
        labels = {
            "input_form": "输入形式", "scope": "支持范围", "error_handling": "错误处理",
            "output_rules": "输出规则", "pending_facts": "待验证事实",
        }
        lines += ["## 本版默认决策表", ""]
        for key, label in labels.items():
            if str(table.get(key) or "").strip():
                lines.append(f"- **{label}**：{table[key]}")
        lines.append("")

    requirements = list(snapshot.requirements)
    if requirements:
        lines += ["## 功能需求", ""]
        for item in requirements:
            title = item.get("name") or item.get("text", "")
            lines += [f"### {item['id']} · {title}", ""]
            lines.append(_line("需求描述", item.get("text")))
            if item.get("user_goal"):
                lines.append(_line("用户目标", item.get("user_goal")))
            if item.get("priority"):
                lines.append(_line("优先级", item.get("priority")))
            if item.get("actors"):
                lines.append(_line("参与者", item.get("actors")))
            if item.get("preconditions"):
                lines.append(_line("前置条件", item.get("preconditions")))
            if item.get("trigger"):
                lines.append(_line("触发方式", item.get("trigger")))
            if item.get("normal_flow"):
                lines.append(_line("正常流程", item.get("normal_flow")))
            if item.get("exceptions"):
                lines.append(_line("异常与边界", item.get("exceptions")))
            if item.get("rules"):
                lines.append(_line("业务规则", item.get("rules")))
            acceptance = [str(value).strip() for value in (item.get("acceptance") or []) if str(value).strip()]
            lines.append(_line("验收条件", acceptance))
            lines.append("")

        acceptance_section = ["## 验收标准", ""]
        for item, acceptance in zip(requirements, acceptance_rows(snapshot)):
            acceptance_section += [
                f"### {acceptance['id']}（{item['id']}）", "",
                acceptance["criterion"], "",
            ]
        acceptance_section += [VERIFY, ""]
        lines += acceptance_section

    lines += ["## 范围限制与非目标", ""]
    constraints = list(getattr(snapshot, "constraints", []) or [])
    non_goals = [
        item for item in constraints
        if (item.get("source") or {}).get("section") == "非目标"
        or str(item.get("text", "")).startswith(("不做 ", "本版不包含：", "不把", "不将"))
    ]
    limits = [item for item in constraints if item not in non_goals]
    if limits:
        lines += [f"- {item['id']} {item['text']}" for item in limits]
    if non_goals:
        lines += ["", "### 明确不做", ""]
        lines += [f"- {item['id']} {item['text']}" for item in non_goals]
    if not constraints:
        lines += ["未声明额外限制。"]

    if getattr(snapshot, "product", None):
        assumptions = snapshot.product.get("assumptions") or []
        decisions = snapshot.product.get("decisions") or []
        if assumptions:
            lines += ["", "## 关键假设", ""]
            for row in assumptions:
                lines.append(f"- {row.get('id', '')} {row.get('text', '')}")
        if decisions:
            lines += ["", "## 自动决策记录", ""]
            for row in decisions:
                lines.append(
                    f"- {row.get('id', '')} {row.get('scope', '')}：{row.get('choice', '')}"
                    f"（策略：{row.get('policy', 'default')}；理由：{row.get('reason', '')}）")
    recommendations = [item for item in snapshot.items
                       if item.get("source", {}).get("actor") == "system:recommendation"]
    if recommendations:
        lines += ["", "## 讨论建议", "", "以下是可调整的设计建议，供规格评审参考。", ""]
        lines += [f"- {item['id']} {item['text']}" for item in recommendations]
    return "\n".join(lines).strip() + "\n"


def render_prd(snapshot: Any, *, draft: bool = False) -> str:
    if draft:
        publication = getattr(snapshot, "publication", None) or {}
        baseline_line = ""
        if publication.get("baseline_version"):
            baseline_line = (f"需求基线：{publication.get('baseline_id', 'BL-001')} "
                             f"v{publication.get('baseline_version')} ｜ "
                             f"基线哈希：`{publication.get('baseline_hash', '')[:16]}`\n\n")
        return (f"# 产品需求文档（PRD 草案）\n\n快照 {snapshot.snapshot_id} v{snapshot.version} "
                f"｜ 状态：待人工确认\n\n"
                f"{baseline_line}发布来源：待人工确认（确认后签核）\n\n"
                f"快照哈希：`{snapshot.hash}`\n\n" + scope_text(snapshot))
    if snapshot.status != "confirmed" or not snapshot.confirmed_by or not snapshot.confirmed_at:
        raise ContractError("UNSIGNED_PRD", "请先发布需求基线并确认快照", "confirmed_by")
    publication = getattr(snapshot, "publication", None) or {}
    source = publication.get("source") or "human_confirmation"
    source_label = {
        "agent_consensus": "AI 多角色共识（自动门禁通过）",
        "human_confirmation": "人工确认",
        "agent_plus_human": "AI 多角色共识 + 人工确认",
    }.get(source, source)
    baseline_line = ""
    if publication.get("baseline_version"):
        baseline_line = (f"需求基线：{publication.get('baseline_id', 'BL-001')} "
                         f"v{publication.get('baseline_version')} ｜ "
                         f"基线哈希：`{publication.get('baseline_hash', '')[:16]}`\n\n")
    return (f"# 产品需求文档（PRD）\n\n快照 {snapshot.snapshot_id} v{snapshot.version} "
            f"｜ 确认人：{snapshot.confirmed_by} ｜ 确认时间：{snapshot.confirmed_at}\n\n"
            f"{baseline_line}发布来源：{source_label}\n\n"
            f"快照哈希：`{snapshot.hash}`\n\n" + scope_text(snapshot))


def prd_ref(snapshot: Any) -> dict[str, Any]:
    text = render_prd(snapshot)
    publication = getattr(snapshot, "publication", None) or {}
    return {
        "file": f"prd.v{snapshot.version}.md",
        "version": snapshot.version,
        "hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "confirmed_by": snapshot.confirmed_by,
        "confirmed_at": snapshot.confirmed_at,
        "confirmation_source": publication.get("source") or "human_confirmation",
        "baseline_id": publication.get("baseline_id"),
        "baseline_hash": publication.get("baseline_hash"),
        "snapshot_hash": snapshot.hash,
    }


def save_prd(snapshot: Any, root: str | Path) -> str:
    text = render_prd(snapshot)
    directory = Path(root)
    versioned = directory / prd_ref(snapshot)["file"]
    if versioned.exists() and versioned.read_text(encoding="utf-8") != text:
        raise ContractError("STALE_PRD", "该版本已签核，不能覆盖旧版 PRD", "snapshot")
    write_text(versioned, text)
    write_text(directory / "prd.md", text)
    return text


def validate_prd(snapshot: Any, text: str) -> None:
    """发布门禁：逐条结构化验收必须可判定并出现在 PRD，不扫描全文正文关键词。"""
    from .baseline import is_valid_acceptance

    for item in snapshot.requirements:
        values = [str(value).strip() for value in (item.get("acceptance") or [])
                  if str(value).strip()]
        if not values or any(not is_valid_acceptance(value) for value in values):
            raise ContractError(
                "PRD_GENERIC_ACCEPTANCE",
                f"需求 {item.get('id', '')} 的验收条件仍是占位或泛化描述",
                f"{item.get('id', '')}.acceptance")
        for value in values:
            if value not in text:
                raise ContractError("PRD_ACCEPTANCE_MISMATCH",
                                    f"PRD 缺少 {item['id']} 的验收条件", "prd")


def trace_requirement(spec: Any, snapshot: Any, requirement_id: str) -> dict[str, Any]:
    """按需求号反向追溯决策、模块、验收与验证方式。"""
    if requirement_id not in snapshot.ids("requirement"):
        raise ContractError("UNKNOWN_REQUIREMENT", f"快照里没有需求 {requirement_id}", "requirement_id")
    mapping = [row for row in spec.mapping if row.get("requirement_id") == requirement_id]
    decision_ids = {identifier for row in mapping for identifier in row.get("decision_ids", [])}
    module_ids = {identifier for row in mapping for identifier in row.get("module_ids", [])}
    decisions = [row for row in spec.decisions
                 if row["id"] in decision_ids or requirement_id in row.get("requirement_ids", [])]
    modules = [row for row in spec.modules
               if row["id"] in module_ids or requirement_id in row.get("requirement_ids", [])]
    acceptance = [row for row in spec.acceptance if row.get("requirement_id") == requirement_id]
    return {
        "requirement": snapshot.by_id(requirement_id),
        "decisions": decisions,
        "modules": modules,
        "mapping": mapping,
        "acceptance": acceptance,
        "verification": [row.get("verify") or row.get("criterion") for row in acceptance],
        "snapshot": {"id": snapshot.snapshot_id, "version": snapshot.version,
                     "hash": snapshot.hash, "confirmed_by": snapshot.confirmed_by,
                     "confirmed_at": snapshot.confirmed_at},
        "spec": {"id": spec.spec_id, "version": spec.version,
                 "snapshot_version": spec.snapshot_version},
        "stale": spec.snapshot_version != snapshot.version,
    }
