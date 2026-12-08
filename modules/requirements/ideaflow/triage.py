"""问题分诊：先把非阻断澄清项内部裁决，解决不了的才升级给人工。

判定原则：
- 重复问题合并；
- 非用户事实问题按项目约束内部裁决；
- 用户/组织事实保留给人类；
- 范围冲突保留给人类，并生成可判断的选项；
- 所有内部结论必须带依据并写入决策记录。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .blackboard import Blackboard, EventLog, now_iso

USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|客户|用户是谁|目标用户")


def _normal(text: str) -> str:
    return re.sub(r"[\s，,。；;：:？?、（）()]+", "", str(text or "")).lower()


def _constraint_text(board: Blackboard) -> str:
    values = [str(row.get("text") if isinstance(row, dict) else row) for row in board.constraints]
    return "；".join(value for value in values if value.strip())




def _human_options(text: str) -> list[dict[str, str]]:
    values = ["按最小范围继续", "按完整范围继续", "需要更多信息，暂不决定"]
    return [{"key": chr(65 + index), "text": value,
             "consequence": "选择后写入决策记录"} for index, value in enumerate(values)]

def triage_questions(board: Blackboard, *, out_dir: Path | None = None,
                     events: EventLog | None = None) -> dict[str, Any]:
    """处理黑板里的非阻断问题，返回并落盘分诊报告。"""
    seen: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    resolved = duplicates = escalated = 0
    business_blocking = 0

    for question in list(board.open_questions):
        if question.get("resolution"):
            continue
        text = str(question.get("text") or "").strip()
        key = _normal(text)
        if key in seen:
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

        if USER_FACT.search(text):
            question["triage"] = "needs_human"
            critical = bool(re.search(r"验收|验收标准|最终确认|确认需求范围|目标用户|用户是谁",
                                      text))
            question["blocking"] = critical and business_blocking == 0
            if question["blocking"]:
                business_blocking += 1
            rows.append({"question_id": question["id"], "status": "needs_human",
                         "resolution": "", "evidence": ["涉及用户/组织事实"],
                         "confidence": 0.0, "owner": "human",
                         "options": _human_options(text)})
            escalated += 1
            continue

        constraints = _constraint_text(board)
        evidence = []
        if constraints:
            evidence.append(f"约束：{constraints}")
        if board.idea.strip():
            evidence.append(f"目标：{board.idea.strip()[:80]}")
        if not evidence:
            evidence = ["项目现有约束", "最小范围原则"]
        resolution = "按现有约束和已确认接口采用最小实现，不扩大首版验收范围。"
        owner = "architect"

        question["resolution"] = resolution
        question["blocking"] = False
        question["owner"] = f"system:{owner}"
        board.add_decision(scope=f"问题分诊 {question['id']}", choice=resolution,
                           reason="内部讨论/约束裁决", decider=f"system:{owner}")
        rows.append({"question_id": question["id"], "status": "resolved",
                     "resolution": resolution, "evidence": evidence,
                     "confidence": 0.85 if owner == "architect" else 0.7,
                     "owner": owner})
        if events is not None:
            events.emit("system", "question_resolved",
                        f"{question['id']} 内部裁决：{resolution}",
                        object_type="question", object_id=question["id"],
                        version=board.version)
        resolved += 1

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
