"""独立 PRD：只从已签核快照生成，不复用讨论提案或规格正文。"""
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
    rows = []
    for item in snapshot.requirements:
        cases = [case for case in (_case_from_acceptance(value)
                                   for value in item.get("acceptance") or [])
                 if case]
        if not cases:
            cases = [{"input": f"打开「{item['text']}」的操作入口一次",
                      "expected": "出现一个可交互的操作入口，未显示未处理异常"}]
        rows.append({
            "id": "ACC-" + item["id"][2:],
            "requirement_id": item["id"],
            "criterion": "；".join(f"输入：{case['input']} → 预期：{case['expected']}"
                                   for case in cases),
            "cases": cases,
            "verify": VERIFY,
        })
    return rows


def scope_text(snapshot: Any) -> str:
    lines = ["## 目标用户与范围", "", "目标用户：未单独指定，按下列使用场景验收", ""]
    for item, acceptance in zip(snapshot.requirements, acceptance_rows(snapshot)):
        lines.extend([f"### {item['id']} · {item['text']}", "",
                      f"{acceptance['id']} ｜ {acceptance['criterion']}", ""])
    lines += [VERIFY, "", "## 范围限制与非目标", ""]
    lines += [f"- {item['id']} {item['text']}" for item in snapshot.constraints] or ["未声明额外限制。"]
    recommendations = [item for item in snapshot.items
                       if item.get("source", {}).get("actor") == "system:recommendation"]
    if recommendations:
        lines += ["", "## 讨论建议", "", "以下是可调整的设计建议，供规格评审参考。", ""]
        lines += [f"- {item['id']} {item['text']}" for item in recommendations]
    return "\n".join(lines) + "\n"


def render_prd(snapshot: Any) -> str:
    if snapshot.status != "confirmed" or not snapshot.confirmed_by or not snapshot.confirmed_at:
        raise ContractError("UNSIGNED_PRD", "请先签核需求快照", "confirmed_by")
    return (f"# 产品需求文档（PRD）\n\n快照 {snapshot.snapshot_id} v{snapshot.version} "
            f"｜ 确认人：{snapshot.confirmed_by} ｜ 确认时间：{snapshot.confirmed_at}\n\n"
            f"快照哈希：`{snapshot.hash}`\n\n" + scope_text(snapshot))


def prd_ref(snapshot: Any) -> dict[str, Any]:
    text = render_prd(snapshot)
    return {
        "file": f"prd.v{snapshot.version}.md",
        "version": snapshot.version,
        "hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "confirmed_by": snapshot.confirmed_by,
        "confirmed_at": snapshot.confirmed_at,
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


def trace_requirement(spec: Any, snapshot: Any, requirement_id: str) -> dict[str, Any]:
    """按需求号反向追溯决策、模块、验收与验证方式。"""
    if requirement_id not in snapshot.ids("requirement"):
        raise ContractError("UNKNOWN_REQUIREMENT", f"快照里没有需求 {requirement_id}", "requirement_id")
    decisions = [row for row in spec.decisions if requirement_id in row.get("requirement_ids", [])]
    modules = [row for row in spec.modules if requirement_id in row.get("requirement_ids", [])]
    acceptance = [row for row in spec.acceptance if row.get("requirement_id") == requirement_id]
    mapping = [row for row in spec.mapping if row.get("requirement_id") == requirement_id]
    # 功能归纳型规格可能用 F-xx 引用需求；按需求序号提供稳定回退。
    try:
        index = int(requirement_id.split("-")[-1]) - 1
    except ValueError:
        index = -1
    if not decisions and 0 <= index < len(spec.decisions):
        decisions = [spec.decisions[index]]
    if not modules and 0 <= index < len(spec.modules):
        modules = [spec.modules[index]]
    if not acceptance and 0 <= index < len(spec.acceptance):
        acceptance = [spec.acceptance[index]]
    if not mapping and 0 <= index < len(spec.mapping):
        mapping = [spec.mapping[index]]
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
