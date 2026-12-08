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

from .blackboard import Blackboard, EventLog, now_iso

USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|客户|用户是谁|目标用户")


BUSINESS_DECISION = re.compile(
    r"验收(?:口径|标准|条件|规则|通过|判定|要求|结果|方式|场景)|如何验收|"
    r"业务(?:规则|逻辑|口径)|计费规则|审批规则|"
    r"输出(?:的?格式|口径|规范|规则|字段)|错误(?:处理|策略|应|提示|码)|"
    r"失败(?:处理|策略|应|提示|后)|退出码|"
    r"(?:功能范围|范围取舍|纳入首版|移出首版)|"
    r"(?:是否|首版|必须).{0,20}(?:支持|包含|纳入|保留|去掉)|"
    r"acceptance criteria|business rules?|output format|error handling|feature scope",
    re.I,
)


def _normal(text: str) -> str:
    return re.sub(r"[\s，,。；;：:？?、（）()]+", "", str(text or "")).lower()


def triage_questions(board: Blackboard, *, out_dir: Path | None = None,
                     events: EventLog | None = None) -> dict[str, Any]:
    """按业务责任分流待解决的问题，返回并落盘分诊报告。"""
    seen: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    resolved = duplicates = escalated = 0

    for objection in board.unresolved_blocking():
        if BUSINESS_DECISION.search(str(objection.get("text") or "")):
            objection.update(human_ready=True, triage="needs_human")

    questions = {question["id"]: question for question in board.open_questions}
    for question in board.open_questions:
        if question.get("resolution"):
            continue
        text = str(question.get("text") or "").strip()
        business_decision = bool(BUSINESS_DECISION.search(text))
        children = question.get("gate_children") or []
        if business_decision:
            question.update(human_ready=True, blocking=True, owner="human", triage="needs_human")
            for child in children:
                if child in questions:
                    questions[child].update(blocking=True, human_ready=True)
        if children or (question.get("human_ready") and not business_decision):
            continue
        key = _normal(text)
        if key in seen and (business_decision or not question.get("human_ready")):
            question["resolution"] = f"与 {seen[key]} 重复，合并处理"
            question["owner"] = "system:triage"
            board.add_decision(scope=f"问题去重 {question['id']}",
                               choice=f"合并到 {seen[key]}",
                               reason="语义重复", decider="system:triage")
            rows.append({"question_id": question["id"], "status": "duplicate",
                         "duplicate_of": seen[key], "resolution": question["resolution"],
                         "evidence": [], "confidence": 1.0, "owner": "system:triage"})
            duplicates += 1
            continue
        seen[key] = question["id"]

        if business_decision or USER_FACT.search(text):
            question["triage"] = "needs_human"
            critical = bool(re.search(r"验收|验收标准|最终确认|确认需求范围|目标用户|用户是谁",
                                      text))
            question["blocking"] = bool(question.get("blocking") or critical)
            rows.append({"question_id": question["id"], "status": "needs_human",
                         "resolution": "", "evidence": [
                             "涉及业务取舍" if business_decision else "涉及用户/组织事实"],
                         "confidence": 0.0, "owner": "human",
                         "options": []})
            escalated += 1
            continue

        # 技术问题交给正式讨论。没有具体结论时保留原阻断级别和原文。
        question["triage"] = "needs_discussion"
        question["owner"] = "system:discussion"
        rows.append({"question_id": question["id"], "status": "needs_discussion",
                     "resolution": "", "evidence": [], "confidence": 0.0,
                     "owner": "discussion"})

    report = {
        "version": 1,
        "generated_at": now_iso(),
        "summary": {"resolved": resolved, "duplicates": duplicates,
                    "needs_human": escalated},
        "questions": rows,
    }
    if out_dir is not None:
        (Path(out_dir) / "resolutions.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
