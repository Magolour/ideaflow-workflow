"""问题分诊：将用户事实与内部讨论问题分流，不在分诊中编造裁决。

判定原则：
- 重复问题合并；
- 非用户事实问题交给正式讨论，不自动写入默认裁决；
- 用户/组织事实保留给人类；
- 验收口径、业务规则、输出和错误策略、功能范围由人工裁决；
- 所有内部结论必须带依据并写入决策记录。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .blackboard import Blackboard, EventLog, _question_key, _question_topic, now_iso

USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|客户|用户是谁|目标用户")

# 每轮最多向用户提交 5 个候选问题，超出部分先转内部讨论收敛。
MAX_HUMAN_CANDIDATES = 5


BUSINESS_DECISION = re.compile(
    r"验收(?:口径|标准|条件|规则|通过|判定|要求|结果)|"
    r"输入(?:的?格式|规范|规则|字段)|运行(?:环境|平台|约束)|"
    r"(?:限定|限制|必须使用的)(?:平台|操作系统|运行时)|"
    r"业务(?:规则|逻辑|口径)|计费规则|审批规则|"
    r"输出(?:的?格式|口径|规范|规则|字段)|错误(?:处理|策略|应|提示|码)|"
    r"失败(?:处理|策略|应|提示|后)|退出码|"
    r"(?:功能范围|范围取舍|纳入首版|移出首版)|"
    r"(?:是否|首版|必须).{0,20}(?:支持|包含|纳入|保留|去掉)|"
    r"acceptance criteria|business rules?|output format|error handling|feature scope",
    re.I,
)


PROCESS_ADVICE = re.compile(
    r"(?:招募|找|安排|邀请|征集).{0,22}(?:试用|体验|访谈|调研)"
    r"|(?:收集|记录).{0,18}(?:首次输入|试用反馈|试用截图|调研样本)"
    r"|(?:验收.{0,8}(?:谁|人员|负责人|负责|排期|组织)|(?:谁|哪个团队).{0,10}(?:验收|主持验收))"
    r"|(?:(?:每|一)(?:年|月|周|天).{0,10}(?:调用|使用).{0,8}(?:几次|多少次)|(?:使用|调用)频次.{0,8}(?:预估|预计|多高))"
)
PRODUCT_CONTRACT = re.compile(
    r"功能范围|是否支持|应用内|系统内|输出格式|输入格式|错误行为|退出码|上限|下限|频率限制|吞吐量"
)


def is_blocking(row: dict) -> bool:
    return bool(row.get("blocking") or row.get("severity") == "blocking")


def link_duplicate(row: dict, canonical: dict, rows: dict[str, dict],
                   board: Blackboard, events: EventLog | None = None) -> None:
    row.update(duplicate_of=canonical["id"], canonical_id=canonical["id"], triage="duplicate")
    if is_blocking(row):
        pending = [canonical["id"]]
        visited = set()
        while pending:
            identifier = pending.pop()
            target = rows.get(identifier)
            if not target or identifier in visited:
                continue
            visited.add(identifier)
            target["blocking"] = True
            if identifier.startswith("OBJ-"):
                target["severity"] = "blocking"
            pending.extend(target.get("gate_children", []))
            if target.get("duplicate_of"):
                pending.append(target["duplicate_of"])
    if events:
        kind = "objection" if row["id"].startswith("OBJ-") else "question"
        events.emit("system", "issue_deduped", f"{row['id']} 合并到 {canonical['id']}",
                    object_type=kind, object_id=row["id"], version=board.version)


def _card_key(text: str) -> str:
    value = re.sub(r'^一次(?=计算失败后[, ])', '', _question_key(text))
    if '错误提示' in value:
        value = re.sub(r'给出(?=(?:可用的)?输入格式示例)', '提供', value)
        value = re.sub(r'(?<=输入格式示例)或修正建议(?=吗?$)', '', value)
    return value


def merge_duplicates(board: Blackboard, events: EventLog | None = None) -> None:
    """合并等价待答项，别名在主项得到有效答复前保持未决。"""
    seen: dict[tuple, dict] = {}
    rows = {row["id"]: row for row in board.open_questions + board.objections}
    for row in sorted(rows.values(), key=lambda item: '输入格式示例或修正建议' not in item['text']):
        if row.get("resolution") or row.get("status") == "resolved" or row.get("duplicate_of"):
            continue
        topic = _question_topic(row["text"])
        fingerprint = _card_key(row["text"])
        kind = "objection" if row["id"].startswith("OBJ-") else "question"
        # 整理后的原子题能跨父项合并，但不能反向归并到自己的父项。
        atom = bool(row.get("parent_id"))
        # 同一道题的选项措辞不是问题身份，不能因选项不同重复要求用户回答。
        key = (atom, topic) if topic else (atom, kind, row.get("target"), fingerprint)
        if not fingerprint:
            continue
        canonical = seen.setdefault(key, row)
        if canonical is row or row.get("gate_children"):
            continue
        link_duplicate(row, canonical, rows, board, events)


def triage_questions(board: Blackboard, *, out_dir: Path | None = None,
                     events: EventLog | None = None) -> dict[str, Any]:
    """分流与统计分开。真正提交人工入口后才计入 needs_human。"""
    rows = board.open_questions + board.objections
    for row in rows:
        if (row.get("resolution") or row.get("status") == "resolved" or row.get("duplicate_of")
                or row.get("gate_children")):
            continue
        if row.get("human_deferred"):
            # 已因超出人工候选上限降级的条目，后续分诊保持内部讨论，不再重新升级为阻断。
            row.update(blocking=False, triage="needs_discussion")
            continue
        text = row["text"]
        if (row["id"].startswith("Q-") and not row.get("parent_id")
                and PROCESS_ADVICE.search(text) and not PRODUCT_CONTRACT.search(text)):
            row.update(blocking=False, human_ready=False, triage="advisory")
            continue
        if row.get("human_ready") or row.get("triage") in {"contract_repair_failed", "technical_error", "technical_deferred"}:
            continue
        business = bool(BUSINESS_DECISION.search(text))
        user_fact = bool(USER_FACT.search(text))
        candidate = business or user_fact
        if row["id"].startswith("Q-") and row.get("blocking_declared") is not False:
            row["blocking"] = is_blocking(row) or business
        row["triage"] = "needs_human_candidate" if candidate else "needs_discussion"
    merge_duplicates(board, events)

    def settled(row):
        return bool(row.get("resolution") or row.get("status") == "resolved"
                    or row.get("duplicate_of") or row.get("gate_children"))

    # 已通过独立复核的人工题先占名额；其余候选按黑板顺序取前若干条，
    # 超出上限的降级为内部讨论项，避免把普通可默认细节全部推给用户。
    ready = sum(1 for row in rows if row.get("human_ready") and not settled(row))
    remaining = max(0, MAX_HUMAN_CANDIDATES - ready)
    for row in rows:
        if (row.get("triage") != "needs_human_candidate" or settled(row)
                or row.get("human_ready") or not row["id"].startswith("Q-")):
            continue
        if remaining > 0:
            remaining -= 1
            continue
        row.update(blocking=False, triage="needs_discussion",
                   human_deferred=f"超出每轮 {MAX_HUMAN_CANDIDATES} 条人工候选上限，先转内部收敛")

    summary = {"resolved": 0, "duplicates": 0, "needs_human": 0, "technical_errors": 0}
    entries = []
    for row in rows:
        status = row.get("triage", "needs_discussion")
        if row.get("duplicate_of"):
            status = "duplicate"
            summary["duplicates"] += 1
        elif row.get("resolution") or row.get("status") == "resolved":
            status = "resolved"
            summary["resolved"] += 1
        elif row.get("triage") == "technical_error":
            status = "technical_error"
            summary["technical_errors"] += 1
        elif row.get("triage") == "technical_deferred":
            status = "technical_deferred"
        elif row.get("human_ready"):
            status = "needs_human"
            summary["needs_human"] += 1
        entry = {"question_id": row["id"], "status": status,
                 "resolution": row.get("resolution") or "",
                 "evidence": list(row.get("resolution_basis_ids") or []),
                 "confidence": 1.0 if status in {"resolved", "duplicate"} else 0.0,
                 "owner": row.get("owner") or row.get("decided_by") or "discussion",
                 "source": row.get("source") or "discussion",
                 "blocking": is_blocking(row)}
        if row.get("duplicate_of"):
            entry.update(duplicate_of=row["duplicate_of"], canonical_id=row.get("canonical_id", row["duplicate_of"]))
        if row.get("options") is not None:
            entry["options"] = row["options"]
        for field in ("repair_fallback", "review_error"):
            if field in row:
                entry[field] = row[field]
        entries.append(entry)
    report = {"version": 1, "generated_at": now_iso(), "summary": summary, "questions": entries}
    if out_dir is not None:
        (Path(out_dir) / "resolutions.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
