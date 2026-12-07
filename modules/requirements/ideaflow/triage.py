"""问题分诊：先把非阻断澄清项内部裁决，解决不了的才升级给人工。

判定原则：
- 重复问题合并；
- 实现细节按约束/标准库边界裁决；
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
IMPLEMENTATION = re.compile(
    r"decimal|float|int|库|依赖|argparse|argv|stdin|stdout|stderr|退出码|精度|小数位|"
    r"表达式|运算符|优先级|括号|一元负号|空格|编程语言|框架|数据结构|实现方式|"
    r"api|接口|存储|数据库",
    re.I,
)
CONFLICT = re.compile(r"还是|取舍|冲突|优先级|范围|必须|放弃|接受|拒绝")


def _normal(text: str) -> str:
    return re.sub(r"[\s，,。；;：:？?、（）()]+", "", str(text or "")).lower()


def _constraint_text(board: Blackboard) -> str:
    values = [str(row.get("text") if isinstance(row, dict) else row) for row in board.constraints]
    return "；".join(value for value in values if value.strip())


def _implementation_resolution(board: Blackboard, text: str) -> tuple[str, list[str], str]:
    constraints = _constraint_text(board)
    lowered = text.lower()
    if "python" in lowered and ("版本" in text or "标准库" in text):
        return ("目标 Python 3.11+；仅使用标准库 argparse、decimal、fractions、shlex、sys。",
                ["运行环境：Python 3.11+", "约束：零第三方依赖"], "architect")
    if "argv" in lowered or "stdin" in lowered:
        return ("首版仅从 argv 读取命令行参数，不读 stdin；若后续同时支持两种来源，argv 优先，冲突时报错。",
                ["CLI 可测试性约定", "首版最小输入范围"], "architect")
    if any(key in text for key in ("表达式", "运算符", "优先级", "括号", "一元负号")):
        return ("首版支持 + - * /、括号和一元负号，按标准优先级求值，忽略空格；不支持连续多运算符。",
                ["四则运算范围", "最小表达式语法"], "architect")
    if "decimal" in lowered:
        return ("首版使用 float，输出保留 2 位小数；不引入 Decimal 或第三方数值库。",
                ["约束：仅使用 Python 标准库", "需求：四则运算/基础精度"],
                "architect")
    if "退出码" in text or "stderr" in text.lower() or "stdout" in text.lower():
        return ("错误信息输出到 stderr，并以非 0 退出码结束；正常结果输出到 stdout。",
                ["CLI 可测试性约定"], "architect")
    if "依赖" in text or "库" in text or "标准库" in constraints:
        return ("仅使用 Python 标准库实现，不新增第三方依赖。",
                [f"约束：{constraints}" if constraints else "项目零第三方依赖边界"],
                "architect")
    return ("按现有约束选择最小实现，保持与已确认需求一致。",
            ["现有规格约束", "最小范围原则"], "architect")


def _human_options(text: str) -> list[dict[str, str]]:
    if any(key in text for key in ("argparse", "命令行", "表达式", "操作数")):
        values = [
            "固定两操作数 + 运算符，例如 calc.py 3 + 4；负数用 -- 分隔",
            "支持任意表达式，例如 calc.py \"1 + 2 * 3\"",
            "两者都支持，首版范围最大",
        ]
    else:
        values = ["按最小范围继续", "按完整范围继续", "需要更多信息，暂不决定"]
    return [{"key": chr(65 + index), "text": value,
             "consequence": "选择后写入决策记录"} for index, value in enumerate(values)]


def triage_questions(board: Blackboard, *, out_dir: Path | None = None,
                     events: EventLog | None = None) -> dict[str, Any]:
    """处理黑板里的非阻断问题，返回并落盘分诊报告。"""
    seen: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    resolved = duplicates = escalated = 0

    for question in list(board.open_questions):
        if question.get("resolution") or question.get("blocking"):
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
            rows.append({"question_id": question["id"], "status": "needs_human",
                         "resolution": "", "evidence": ["涉及用户/组织事实"],
                         "confidence": 0.0, "owner": "human",
                         "options": _human_options(text)})
            escalated += 1
            continue

        if IMPLEMENTATION.search(text):
            resolution, evidence, owner = _implementation_resolution(board, text)
        elif CONFLICT.search(text) and re.search(r"范围|优先级|取舍|放弃|冲突", text):
            question["triage"] = "needs_human"
            rows.append({"question_id": question["id"], "status": "needs_human",
                         "resolution": "", "evidence": ["范围/优先级需要业务决定"],
                         "confidence": 0.0, "owner": "human",
                         "options": _human_options(text)})
            escalated += 1
            continue
        else:
            resolution = "按最小范围继续；未发现影响验收的分歧。"
            evidence = ["非阻断澄清项", "最小范围原则"]
            owner = "ba"

        question["resolution"] = resolution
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
