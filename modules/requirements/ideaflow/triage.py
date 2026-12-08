"""问题分诊：将用户事实与内部讨论问题分流，不在分诊中编造裁决。

判定原则：
- 重复问题合并；
- 非用户事实问题交给正式讨论，不自动写入默认裁决；
- 用户/组织事实保留给人类；
- 范围冲突先在讨论中整理，必要时用业务语言向人类提问；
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


def triage_questions(board: Blackboard, *, out_dir: Path | None = None,
                     events: EventLog | None = None) -> dict[str, Any]:
    """处理黑板里的非阻断问题，返回并落盘分诊报告。"""
    seen: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    resolved = duplicates = escalated = 0

    for question in list(board.open_questions):
        if question.get("resolution") or question.get("human_ready") or question.get("gate_children"):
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
            question["blocking"] = bool(question.get("blocking") or critical)
            rows.append({"question_id": question["id"], "status": "needs_human",
                         "resolution": "", "evidence": ["涉及用户/组织事实"],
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
