"""阶段编排：想法 → 澄清 → 发散 → 批判 → 回应 → 整合 → 签署 → 收敛 → Proposal。

分工遵循文档第一部分 1.3：阶段路由、轮次循环与终止判断由代码控制，
模型只负责生成阶段内容；任何模型输出都要经过契约校验才能写入黑板。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .agents import Agent, MockAgent, isolated_context
from .blackboard import Blackboard, EventLog, _question_topic, now_iso
from .contracts import ContractError, validate_stances, validate_synthesis
from .convergence import (consensus_from, divergence_map, evaluate_termination,
                          integrity_issues, key_opinions, needs_counterexample,
                          option_support)
from .proposal import render_proposal
from .triage import triage_questions
from .roles import DISCUSSION_ROLES, SYNTHESIZER, role_card

Progress = Callable[[str], None]


@dataclass
class RunResult:
    run_id: str
    out_dir: Path
    board: Blackboard
    events: EventLog
    proposal_path: Path
    report: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return self.report


def slugify(text: str, limit: int = 18) -> str:
    """生成文件名用的短标识，保留中文，去掉路径非法字符。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text, flags=re.UNICODE).strip("-")
    return (cleaned[:limit] or "idea").strip("-")


def _claims_view(board: Blackboard) -> list[dict[str, str]]:
    """给讨论角色看的论点视图：只有编号、角色、文本和依据类型。"""
    return [{"id": row["id"], "role": row["role"], "text": row["text"],
             "evidence": row["evidence"]} for row in board.claims]


def _dedupe_objections(raw: dict[str, Any], board: Blackboard) -> dict[str, Any]:
    """同一论点上的同一句话只记一次，用于判断“是否出现新增异议”。"""
    existing = {(row["target"], row["text"]) for row in board.objections}
    fresh = [row for row in raw.get("objections", [])
             if (row.get("target"), row.get("text")) not in existing]
    return {**raw, "objections": fresh}



def clarify_questions(idea: str, constraints: list[str] | None = None,
                      agent: Agent | None = None) -> list[dict[str, Any]]:
    """只跑需求分析的首轮澄清，供 Web 端在正式生成前收集人工答复。"""
    if not idea.strip():
        raise ContractError("EMPTY_IDEA", "想法不能为空", "idea")
    agent = agent or MockAgent()
    board = Blackboard(idea, constraints)
    raw = agent.respond("clarify", role_card("ba"), isolated_context(idea, board.constraints))
    board.add_role_output(raw, role_id="ba", stage="clarify")
    rows = list(board.open_questions)
    for row in rows:
        row["blocking"] = True
    return rows


AnswerGate = Callable[[list[dict[str, Any]]], dict[str, str]]



def _option_rows(values: list[str]) -> list[dict[str, str]]:
    cleaned: list[str] = []
    for value in values:
        text = re.sub(r"^[\s`'\"“”‘’]+|[\s`'\"“”‘’。；;，,？?]+$", "", str(value)).strip()
        if text and text not in cleaned and len(text) <= 80:
            cleaned.append(text)
    if not (2 <= len(cleaned) <= 6):
        return []
    return [{"key": chr(65 + index), "text": text,
             "consequence": "选择后作为人工答复写入决策记录"}
            for index, text in enumerate(cleaned)]


def _strip_inline_question(value: str) -> str:
    """题干内部带问号时，只在问号前确实是题干的情况下取后半句。"""
    parts = re.split(r"[？?]", str(value), maxsplit=1)
    if len(parts) == 2 and re.search(r"谁|什么|哪些|是否|明确|原始描述|目标用户|用户是谁",
                                     parts[0]):
        return parts[1].strip()
    return parts[0].strip()


def _clean_choice_option(text: str) -> str:
    """去掉“目标用户是谁？是……”这类题干前缀，只保留真正可选项。"""
    value = re.sub(r"^[\s`'\"“”‘’]+|[\s`'\"“”‘’。；;，,？?]+$", "", str(text)).strip()
    value = re.sub(
        r"^(?:原始描述|问题|题干)?(?:是否)?(?:明确|说明|指出|要求|希望|主要|一般)?"
        r"(?:的)?(?:目标用户|目标人群|用户|使用者)?"
        r"(?:是|为|包括|主要有|主要是|应为|需要)?",
        "", value,
    ).strip()
    value = re.sub(r"^(?:是|为|包括|主要有|主要是)", "", value).strip()
    if re.fullmatch(r"(?:目标用户|目标人群|用户|使用者)?(?:是谁|是什么|是哪些|是哪种|谁|什么)",
                    value):
        return ""
    return value


def _explicit_options(text: str) -> list[dict[str, str]]:
    """只提取题目里已经写出的候选，不补充任何额外选项。"""
    # A. / B. / C. 或 A、 / B、
    marked = re.findall(
        r"(?:^|[\s，,；;：:])([A-F])[.、:：)]\s*([^A-F\n；;]+?)"
        r"(?=\s*[A-F][.、:：)]|$)", text, flags=re.UNICODE)
    if len(marked) >= 2:
        return _option_rows([value for _, value in marked])

    for pattern in (r"（\d+）", r"\(\d+\)"):
        if len(re.findall(pattern, text)) >= 2:
            return _option_rows([part for part in re.split(pattern, text) if part.strip()])

    numbered = re.findall(
        r"(?:^|[\s，,；;：:])(?:\d+[.)]\s+|\d+、\s*|（\d+）|\(\d+\))\s*([^\n；;]+?)"
        r"(?=\s*(?:\d+[.)]\s+|\d+、\s*|（\d+）|\(\d+\))|$)", text)
    if len(numbered) >= 2:
        return _option_rows(numbered)

    if "请说明" in text:
        return []

    # 冒号后的并列项：单个表达式、多个 token、标准输入管道
    for separator in ("：", ":"):
        if separator in text:
            tail = text.split(separator)[-1].strip()
            tail = re.split(r"[？?]", tail, maxsplit=1)[0].strip().rstrip("。 ")
            if "还是" in tail:
                left, right = tail.split("还是", 1)
                if re.search(r"哪些|是否|必须", left):
                    return []
                if re.search(r"[、，,]\s*是否", right):
                    return []
                values = re.split(r"[、，,]", left)
                values.append(right)
                values = [re.sub(r"^(?:是|会|也要|还要|还是)", "", str(item)).strip()
                          for item in values]
                return _option_rows(values)
            if re.search(r"什么|多少|如何|怎么|为什么|谁|何时|哪里", tail):
                return []
            values = re.split(r"[、，,]", tail)
            return _option_rows(values) if len(values) >= 2 else []
    return []


def _fallback_options(text: str) -> list[dict[str, str]]:
    """任何进入人工面板的问题都至少有可点击选项，避免只剩自定义输入。"""
    value = str(text or "")
    if re.search(r"目标用户|目标人群|用户类型|用户是谁|使用者|终端用户|用户群体", value):
        return _option_rows(["终端用户", "非技术用户", "两者都覆盖"])
    if re.search(r"谁|负责人|验收人", value):
        return _option_rows(["产品负责人", "项目负责人", "客户/用户代表"])
    if re.search(r"时间|期限|何时|多久|截止", value):
        return _option_rows(["本周内", "两周内", "一个月内"])
    if re.search(r"预算|成本|费用", value):
        return _option_rows(["无额外预算", "小规模预算", "需要另行申请"])
    if re.search(r"数字|整数|小数|负数|精度|除零", value):
        return _option_rows(["仅整数", "整数和小数", "整数、小数和负数"])
    if re.search(r"用户|使用者|终端", value):
        return _option_rows(["终端用户", "非技术用户", "两者都覆盖"])
    if re.search(r"范围|优先级|取舍", value):
        return _option_rows(["最小范围", "完整范围", "分阶段实现"])
    return _option_rows(["按最小范围继续", "按完整范围继续", "需要更多信息"])


def _clarify_options(text: str) -> list[dict[str, str]]:
    """按题目性质给选项：显式候选照抄，是/否题只给是/否，其余只留自定义。"""
    value = str(text or "").strip()
    if not value:
        return []
    # 旧版模型会在问题后附加“场景/不回答后果”，这些不是题干。
    value = re.split(r"[；;]\s*(?:场景|不回答后果|不回答|如果)", value)[0]
    value = re.split(r"(?:场景|不回答后果|不回答时|如果不回答)[：:]", value)[0].strip()

    if value.count("；") >= 2 and not re.search(r"[？?]", value):
        return _fallback_options(value)
    explicit = _explicit_options(value)
    if explicit:
        return explicit
    if "请说明" in value:
        return _fallback_options(value)

    # 以“是否”开头的是非题，即使后面还附带追问，也先给是/否。
    if re.match(r"^\s*是否", value):
        return _option_rows(["是", "否"])

    # “A 还是 B” 型二选一
    if "还是" in value:
        left, right = value.split("还是", 1)
        if re.search(r"什么|多少|如何|怎么|谁|何时|哪里", right):
            return _fallback_options(value)
        left = re.sub(r"^.*?[：:]", "", left)
        if re.search(r"哪些|必须", left):
            return _fallback_options(value)
        values = re.split(r"[、]", left)
        values.append(right)
        values = [re.sub(r"[？?]+\s*$", "", str(item)).strip() for item in values]
        values = [_strip_inline_question(item) for item in values]
        values = [re.sub(r"^.*?希望", "", item).strip() if "希望" in item else item
                  for item in values]
        values = [re.sub(r"^.*?是否(?:主要)?(?:为|是)?", "", item).strip()
                  for item in values]
        values = [re.sub(r"^(?:是否|要不要|能否|需不需要)?(?:首版)?"
                         r"(?:输入格式|输入形式|格式)?(?:计算器)?"
                         r"(?:应|需要|必须)?(?:是|为)?"
                         r"(?:支持|采用|使用|接受|要求|允许)?"
                         r"(?:是|会|也要|还要|还是)?", "", str(item)).strip()
                  for item in values]
        values = [re.sub(r"^(?:是|会|也要|还要|还是)", "", item).strip() for item in values]
        values = [_clean_choice_option(item)
                  if re.search(r"[？?]|^(?:原始描述|明确|目标用户是|目标用户是谁)", item)
                  else item
                  for item in values]
        rows = _option_rows([item for item in values if item])
        if rows:
            return rows

    # 具体信息题：即使没有显式候选，也给通用可选方向，保留自定义入口。
    if re.search(r"谁|什么|哪些|如何|怎么|多少|何时|哪里|哪种", value):
        return _fallback_options(value)

    # 单一的是非题只给“是 / 否”
    if re.search(r"是否|要不要|能否|需不需要|有没有|吗[？?]?$", value):
        return _option_rows(["是", "否"])

    return _fallback_options(value)


def _question_requires_answer(text: str) -> bool:
    """题面明确写了“不回答就无法继续”的，才作为阻断项。"""
    return bool(re.search(r"不(?:回答|答复)", str(text or "")))



def _human_objection(row: dict[str, Any]) -> dict[str, Any]:
    """把阻断异议转成普通人能判断的一句话和选项，原文保留在 original。"""
    text = str(row.get("text") or "")
    if any(key in text for key in ("argparse", "命令行", "表达式", "操作数")):
        return {
            "text": "首版命令行输入方式需要二选一：固定两个操作数，还是支持任意表达式？",
            "options": [
                {"key": "A", "text": "固定两操作数 + 运算符，例如 calc.py 3 + 4；负数用 -- 分隔"},
                {"key": "B", "text": "支持任意表达式，例如 calc.py \"1 + 2 * 3\""},
                {"key": "C", "text": "两者都支持，首版范围最大"},
            ],
            "original": text,
        }
    return {
        "text": f"讨论存在无法自动裁决的分歧：{text}",
        "options": [
            {"key": "A", "text": "按最小范围继续"},
            {"key": "B", "text": "按完整范围继续"},
            {"key": "C", "text": "需要更多信息，先保留为待定"},
        ],
        "original": text,
    }


def _objection_view_key(row: dict[str, Any]) -> str:
    view = _human_objection(row)
    return re.sub(r"[\s，,。；;：:？?、（）()]+", "",
                  view["text"]).lower() + "|" + "|".join(
        option["text"] for option in view["options"])


def _dedupe_blocking_objections(board: Blackboard, events: EventLog) -> None:
    """同一个可裁决问题只保留一条，避免 6 个角色各提一次变成 6 条阻断。"""
    seen: dict[str, dict[str, Any]] = {}
    for row in board.objections:
        if row.get("status") != "open" or row.get("severity") != "blocking":
            continue
        key = _objection_view_key(row)
        if key not in seen:
            seen[key] = row
            continue
        canonical = seen[key]
        row["status"] = "resolved"
        row["resolution"] = f"与 {canonical['id']} 重复，合并处理"
        row["decided_by"] = "system:dedupe"
        row["outcome"] = "system"
        row["duplicate_of"] = canonical["id"]
        events.emit("system", "objection_deduped",
                    f"{row['id']} 与 {canonical['id']} 重复，已合并",
                    object_type="objection", object_id=row["id"], version=board.version)


def _needs_human_question(text: str) -> bool:
    """只有涉及用户/组织事实的澄清才留给人类；其余内部按假设解决。"""
    return bool(re.search(r"谁|负责人|验收人|预算|期限|截止|联系方式|客户|用户是谁", str(text or "")))


def _resolve_optional_internally(board: Blackboard, events: EventLog) -> None:
    for row in list(board.open_questions):
        if row.get("resolution") or row.get("blocking"):
            continue
        if _needs_human_question(row["text"]):
            continue
        row["resolution"] = "内部讨论按最小范围继续"
        row["owner"] = "system:assumed"
        board.add_decision(scope=f"内部澄清 {row['id']}",
                           choice="按最小范围继续",
                           reason="非阻断澄清项，内部讨论未形成分歧，按默认假设继续",
                           decider="system:assumed")
        events.emit("system:assumed", "question_resolved_internally",
                    f"{row['id']} 内部按假设解决：{row['text']}",
                    object_type="question", object_id=row["id"], version=board.version)


def _pending_items(board: Blackboard, answers: dict[str, str] | None) -> list[dict[str, Any]]:
    """把待人工处理的项整理成一张清单：阻断项在前，可选的待澄清问题在后。

    两类都给人留了答复位置：澄清问题按文本答复；阻断异议由人裁决后关闭。
    阻断项不答复就无法继续，可选项答不答都不影响流程。
    """
    answered = {key for key, value in (answers or {}).items() if str(value or "").strip()}
    blocking: list[dict[str, Any]] = []
    optional: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_topics: set[str] = set()
    seen_objections: set[str] = set()

    def key(text: str) -> str:
        return re.sub(r"[\s，,。；;：:？?、（）()]+", "", str(text or "")).lower()

    for row in board.open_questions:
        if row.get("resolution") or row["id"] in answered:
            continue
        if key(row["text"]) in seen:
            continue
        topic = _question_topic(row["text"])
        if topic and topic in seen_topics:
            continue
        seen.add(key(row["text"]))
        if topic:
            seen_topics.add(topic)
        item = {"kind": "question", "id": row["id"], "text": row["text"],
                "blocking": bool(row.get("blocking")),
                "source": row.get("source", ""), "round": board.round,
                "options": list(row.get("options") or []) or _clarify_options(row["text"]),
                "if_undecided": "未知，按假设继续"}
        (blocking if item["blocking"] else optional).append(item)
    for row in board.unresolved_blocking():
        if key(row["text"]) in seen:
            continue
        view = _human_objection(row)
        objection_key = _objection_view_key(row)
        if objection_key in seen_objections:
            continue
        seen_objections.add(objection_key)
        blocking.append({"kind": "objection", "id": row["id"], "text": view["text"],
                         "original": view["original"], "options": view["options"],
                         "blocking": True, "source": "discussion",
                         "round": int(row.get("round") or board.round),
                         "severity": row.get("severity", "blocking"),
                         "consequence": row.get("consequence", ""),
                         "if_undecided": "阻断不解除，讨论无法收敛"})
    return blocking + optional[:5]


def run(idea: str, *, constraints: list[str] | None = None,
        out_dir: str | Path = "runs", agent: Agent | None = None,
        answers: dict[str, str] | None = None,
        resolutions: dict[str, str] | None = None,
        max_rounds: int = 2, threshold: float = 0.7,
        progress: Progress | None = None,
        on_progress_event: Callable[[dict[str, Any]], None] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
        await_answers: bool = False,
        answer_gate: AnswerGate | None = None) -> RunResult:
    if not idea.strip():
        raise ContractError("EMPTY_IDEA", "想法不能为空", "idea")
    if max_rounds < 1:
        raise ContractError("INVALID_FIELD", "max_rounds 至少为 1", "max_rounds")

    agent = agent or MockAgent()
    answers = dict(answers or {})
    say = progress or (lambda message: None)
    def emit_progress(event):
        if wait_if_paused and event["type"] in {"substage_start", "role_start"}:
            wait_if_paused()
        if on_progress_event:
            on_progress_event(event)
    warnings: list[dict[str, Any]] = []

    def warn(stage: str, role: Any, error: ContractError) -> None:
        warnings.append({"stage": stage, "role": role.id,
                         "code": error.code, "message": error.message})
        detail = f"{error.code} {error.message}".strip()
        say(f"  ! {role.name} 在 {stage} 阶段失败，已跳过：{detail}")

    def _role_claims_count(role_id: str) -> int:
        return sum(1 for row in board.claims if row.get("role") == role_id)

    def safe_respond(stage: str, role: Any, context: dict[str, Any]) -> dict[str, Any] | None:
        """单个角色失败不终止整条讨论；记警告后跳过该角色。"""
        emit_progress({
            "type": "role_start",
            "phase": "discussion",
            "substage": board.stage,
            "role": role.id,
            "round": board.round,
        })
        try:
            raw = agent.respond(stage, role, context)
        except ContractError as error:
            warn(stage, role, error)
            emit_progress({
                "type": "role_failed",
                "phase": "discussion",
                "substage": board.stage,
                "role": role.id,
                "round": board.round,
            })
            return None
        emit_progress({
            "type": "role_done",
            "phase": "discussion",
            "substage": board.stage,
            "role": role.id,
            "round": board.round,
        })
        return raw

    def safe_output(stage: str, role: Any, raw: dict[str, Any] | None) -> dict[str, Any] | None:
        """模型输出不合契约时同样按角色隔离，不写入黑板。"""
        if raw is None:
            return None
        try:
            out = board.add_role_output(raw, role_id=role.id, stage=stage)
        except ContractError as error:
            warn(stage, role, error)
            emit_progress({
                "type": "role_failed",
                "phase": "discussion",
                "substage": board.stage,
                "role": role.id,
                "round": board.round,
            })
            return None
        emit_progress({
            "type": "role_done",
            "phase": "discussion",
            "substage": board.stage,
            "role": role.id,
            "round": board.round,
            "claims_count": _role_claims_count(role.id),
        })
        return out
    created_at = now_iso()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-{slugify(idea)}"
    target = Path(out_dir) / run_id
    suffix = 2
    while target.exists():  # 同一秒内多次运行也不覆盖旧结果
        target = Path(out_dir) / f"{run_id}-{suffix}"
        suffix += 1
    run_id = target.name
    target.mkdir(parents=True, exist_ok=False)
    if hasattr(agent, "bind_run"):
        agent.bind_run(target)

    board = Blackboard(idea, constraints)
    events = EventLog()
    events.emit("system", "run_created",
                f"实例创建，角色实现 {agent.name}，约束 {len(board.constraints)} 条",
                object_type="run", object_id=run_id, version=board.version)

    def ask_human(stage_label: str) -> None:
        """把待处理的阻断项与待澄清问题交给人工，等答复后再继续。

        回调只负责等人；收到什么由这里落到黑板上：澄清问题进答复表，
        阻断异议按人工裁决关闭。没有开启等待时不打扰调用方。
        """
        items = _pending_items(board, answers)
        blocking_items = [item for item in items if item["blocking"]]
        if not (await_answers and answer_gate and items):
            return
        blocking = len(blocking_items)
        say(f"等待人工处理：{stage_label} {len(items)} 项（阻断 {blocking} 项）")
        events.emit("human", "questions_pending",
                    f"等待人工处理 {len(items)} 项（阻断 {blocking} 项）",
                    object_type="run", object_id=run_id, version=board.version)
        received = answer_gate(items) or {}
        timed_out = received.pop("__timeout__", "") == "1"
        by_id = {item["id"]: item for item in items}
        for item_id, value in received.items():
            text = str(value or "").strip()
            item = by_id.get(item_id)
            if not text or item is None:
                continue
            if item["kind"] == "objection":
                board.resolve_objection(item_id, text)
                events.emit("human", "objection_resolved",
                            f"{item_id} 由人工裁决：{text}",
                            object_type="objection", object_id=item_id,
                            version=board.version)
            else:
                answers[item_id] = text
        if timed_out:
            for item in blocking_items:
                if item["id"] in received:
                    continue
                if item["kind"] == "objection":
                    board.resolve_objection(item["id"], "超时未裁决，按假设继续")
                    events.emit("human:assumed", "objection_timeout",
                                f"{item['id']} 等待超时，按假设继续",
                                object_type="objection", object_id=item["id"],
                                version=board.version)
                else:
                    board.resolve_question(item["id"], "未知，按假设继续",
                                           owner="human:assumed")
                    events.emit("human:assumed", "question_timeout",
                                f"{item['id']} 等待超时，按假设继续",
                                object_type="question", object_id=item["id"],
                                version=board.version)
        say("等待超时，按假设继续" if timed_out else "收到人工答复，继续讨论")

    # ---------- 阶段 1：首轮澄清 ----------
    board.stage = "clarify"
    events.stage = "clarify"
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "clarify", "round": 0})
    say("阶段 1/7 首轮澄清：需求分析角色提出只能由人回答的阻断问题")
    clarify = safe_respond("clarify", role_card("ba"),
                           isolated_context(idea, board.constraints))
    before = len(board.open_questions)
    blocking = []
    if clarify is not None:
        clarify_output = safe_output("clarify", role_card("ba"), clarify)
        if clarify_output is not None:
            blocking = board.open_questions[before:]
            for row in blocking:
                row["blocking"] = True
            events.emit("ba", "clarify_questions", f"提出 {len(blocking)} 个阻断问题",
                        object_type="blackboard", object_id=run_id, version=board.version)

    # 首轮澄清也先分诊：技术问题内部裁决，只有用户事实才进人工面板。
    triage_questions(board, out_dir=target, events=events)
    ask_human("首轮澄清")

    for row in list(board.open_questions):
        answer = (answers or {}).get(row["id"], "").strip()
        if answer:
            board.resolve_question(row["id"], answer, owner="human")
            board.add_decision(scope=f"澄清 {row['id']}", choice=answer,
                               reason="人工答复", decider="human")
            events.emit("human", "question_answered", f"{row['id']}：{answer}",
                        object_type="question", object_id=row["id"], version=board.version)
        elif row.get("blocking"):
            board.resolve_question(row["id"], "未知，按假设继续", owner="human:assumed")
            board.add_decision(scope=f"澄清 {row['id']}", choice="未知，按假设继续",
                               reason="未答复，按文档约定标记为假设继续",
                               decider="human:assumed")
            events.emit("human:assumed", "question_skipped",
                        f"{row['id']} 未答复，按假设继续", object_type="question",
                        object_id=row["id"], version=board.version)
    board.checkpoint("clarify")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "clarify", "round": 0})

    # ---------- 阶段 2：独立发散（互不可见） ----------
    board.stage = "diverge"
    board.round = 1
    events.stage = "diverge"
    events.round = 1
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "diverge", "round": 1})
    say("阶段 2/7 独立发散：6 个角色并行、互不可见")
    for role in DISCUSSION_ROLES:
        # 每次都给一份全新上下文，只含原始输入，杜绝互相污染
        raw = safe_respond("diverge", role,
                           deepcopy(isolated_context(idea, board.constraints)))
        if raw is None:
            continue
        output = safe_output("diverge", role, raw)
        if output is None:
            continue
        events.emit(role.id, "claims_written",
                    f"{role.name}：{len(output['claim_ids'])} 条主张、"
                    f"{len(output['assumption_ids'])} 条假设",
                    object_type="claim", object_id=",".join(output["claim_ids"]) or "—",
                    version=board.version)
        say(f"  · {role.name}：{len(output['claim_ids'])} 条主张")
    board.checkpoint("diverge")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "diverge", "round": 1})

    # ---------- 阶段 3—4：批判与回应（最多 max_rounds 轮） ----------
    rounds_without_new = 0
    termination: dict[str, Any] = {}
    view = _claims_view(board)
    for round_no in range(1, max_rounds + 1):
        board.stage = "critique"
        board.round = round_no + 1
        events.stage = "critique"
        events.round = round_no + 1
        emit_progress({"type": "substage_start", "phase": "discussion", "substage": "critique", "round": round_no})
        say(f"阶段 3/7 第 {round_no} 轮结构化批判：必须引用论点编号并表态")
        new_objections = 0
        for role in DISCUSSION_ROLES:
            say(f"  · 批判：{role.name}（{round_no + 1} 轮）…")
            raw = safe_respond("critique", role,
                               deepcopy({"idea": idea, "constraints": board.constraints,
                                         "claims": view}))
            if raw is None:
                continue
            raw = _dedupe_objections(raw, board)
            if not raw["claims"] and not raw["objections"] and not raw["questions"]:
                # 本轮只是重复了已有异议，没有新增内容，按正常情况跳过
                continue
            output = safe_output("critique", role, raw)
            if output is None:
                continue
            new_objections += len(output["objections"])
        events.emit("host", "round_critique",
                    f"第 {round_no} 轮新增 {new_objections} 条异议",
                    object_type="run", object_id=run_id, version=board.version)
        emit_progress({"type": "substage_end", "phase": "discussion", "substage": "critique", "round": round_no})

        board.divergence = divergence_map(board)
        board.stage = "respond"
        events.stage = "respond"
        emit_progress({"type": "substage_start", "phase": "discussion", "substage": "respond", "round": round_no})
        pending = board.open_objections()
        for role in DISCUSSION_ROLES:
            mine = [row for row in pending
                    if board.claim_by_id(row["target"])["role"] == role.id]
            if not mine:
                continue
            payload = [{"id": row["id"], "target": row["target"],
                        "target_role": role.id, "text": row["text"],
                        "severity": row["severity"],
                        "divergence": board.divergence.get(row["id"], "")} for row in mine]
            raw = safe_respond("respond", role,
                               deepcopy({"idea": idea, "objections": payload,
                                         "round": round_no}))
            if raw is None:
                continue
            signed = safe_output("respond", role, raw)
            if signed is None:
                continue
            board.apply_responses(role.id, signed["responses"])
            events.emit(role.id, "objections_answered",
                        f"{role.name} 回应 {len(signed['responses'])} 条异议",
                        object_type="objection", object_id=run_id, version=board.version)

        termination = evaluate_termination(board, max_rounds=max_rounds,
                                           threshold=threshold,
                                           rounds_without_new=rounds_without_new)
        emit_progress({"type": "substage_end", "phase": "discussion", "substage": "respond", "round": round_no})
        events.emit("host", "termination_checked", termination["label"],
                    object_type="run", object_id=run_id, version=board.version)
        say(f"  · 终止判断：{termination['label']}")
        if termination["stop"]:
            break
        rounds_without_new = 0 if new_objections else rounds_without_new + 1
    board.checkpoint("discussion")

    # ---------- 阶段 5：整合 ----------
    board.stage = "synthesize"
    events.stage = "synthesize"
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "synthesize", "round": board.round})
    say("阶段 4/7 方案整合：保留来源与少数意见，生成候选方案与估算")
    emit_progress({"type": "role_start", "phase": "discussion", "substage": "synthesize", "role": SYNTHESIZER.id, "round": board.round})
    try:
        raw = agent.respond("synthesize", SYNTHESIZER,
                            deepcopy({"idea": idea, "constraints": board.constraints,
                                      "claims": view}))
        synthesis = validate_synthesis(raw, known_claims={row["id"] for row in board.claims})
    except Exception:
        emit_progress({"type": "role_failed", "phase": "discussion", "substage": "synthesize", "role": SYNTHESIZER.id, "round": board.round})
        raise
    emit_progress({"type": "role_done", "phase": "discussion", "substage": "synthesize", "role": SYNTHESIZER.id, "round": board.round})
    for row in synthesis["options"]:
        board.add_option(**row)
    for row in synthesis["decisions"]:
        board.add_decision(**row, decider="AI 建议")
    board.not_adopted = synthesis["not_adopted"]
    for row in synthesis["non_goals"]:
        board.add_non_goal(row["item"], row["reason"])
    board.narrative = synthesis["narrative"]
    board.work_packages = synthesis["work_packages"]
    for text in synthesis["open_questions"]:
        board.add_question(text, source="synthesizer")
    events.emit("synthesizer", "options_created",
                f"生成 {len(synthesis['options'])} 个候选方案、"
                f"{len(synthesis['work_packages'])} 个工作包",
                object_type="option", object_id=run_id, version=board.version)
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "synthesize", "round": board.round})

    # ---------- 阶段 6：立场签署 ----------
    board.stage = "sign"
    events.stage = "sign"
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "sign", "round": board.round})
    say("阶段 5/7 立场签署：赞同／有条件赞同／反对／未评审")
    option_view = [{"id": row["id"], "key": row["key"], "name": row["name"]}
                   for row in board.options]
    for role in DISCUSSION_ROLES:
        say(f"  · 签署：{role.name}…")
        raw = safe_respond("sign", role, deepcopy({"idea": idea, "options": option_view}))
        if raw is None:
            continue
        try:
            signed = validate_stances(raw, role_id=role.id,
                                      known_options={row["id"] for row in board.options})
        except ContractError as error:
            warn("sign", role, error)
            emit_progress({"type": "role_failed", "phase": "discussion", "substage": "sign", "role": role.id, "round": board.round})
            continue
        for item in signed["stances"]:
            board.record_stance(role.id, item["option"], item["stance"],
                                reason=item["reason"], condition=item["condition"])
        events.emit(role.id, "stances_signed",
                    f"{role.name} 签署 {len(signed['stances'])} 个方案",
                    object_type="stance", object_id=run_id, version=board.version)
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "sign", "round": board.round})

    # ---------- 阶段 7：伪共识检查与整合复核 ----------
    board.stage = "guard"
    events.stage = "review"
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "guard", "round": board.round})
    if needs_counterexample(board):
        say("阶段 6/7 伪共识检查：全部立场一致，要求质疑者提出反例")
        raw = safe_respond("counterexample", role_card("skeptic"),
                           deepcopy({"idea": idea, "options": option_view}))
        if raw is None:
            board.set_pseudo_check({"triggered": False, "raised": [],
                                    "note": "质疑角色生成反例失败，本次未触发复核"})
        else:
            output = safe_output("guard", role_card("skeptic"), raw)
            if output is None:
                board.set_pseudo_check({"triggered": False, "raised": [],
                                        "note": "质疑角色输出不合格，本次未触发复核"})
            else:
                board.set_pseudo_check({"triggered": True, "raised": output["claim_ids"],
                                    "note": "全票通过，主持人要求质疑者提供反例"})
                events.emit("host", "pseudo_consensus_probe",
                            f"触发反例复核，新增 {len(output['claim_ids'])} 条反面论点",
                            object_type="claim", object_id=",".join(output["claim_ids"]),
                            version=board.version)
    else:
        board.set_pseudo_check({"triggered": False, "raised": [],
                                "note": "存在反对立场，未触发全票复核"})

    adopted = [claim_id for row in board.decisions for claim_id in row.get("based_on", [])]
    not_adopted = [row["claim"] for row in board.not_adopted]
    for role in DISCUSSION_ROLES:
        own = [{"id": row["id"], "text": row["text"], "evidence": row["evidence"]}
               for row in board.claims if row["role"] == role.id]
        if not own:
            continue
        say(f"  · 复核：{role.name}…")
        raw = safe_respond("review", role,
                           deepcopy({"claims": own, "adopted": adopted,
                                     "not_adopted": not_adopted}))
        if raw is None:
            continue
        review_output = safe_output("review", role, raw)
        if review_output is None:
            continue
        own_ids = {row["id"] for row in own}
        reviews = [row for row in review_output["reviews"] if row["claim"] in own_ids]
        if not reviews:
            continue
        board.apply_reviews(role.id, reviews)
    for issue in integrity_issues(board):
        board.objections.append({
            "id": f"OBJ-{len(board.objections) + 1:03d}",
            "role": "system", "round": board.round,
            "target": issue["claim"],
            "text": f"整合复核发现主张被{issue['verdict']}：{issue['note']}",
            "consequence": "方案与讨论结论不一致，须修订后再确认",
            "severity": "blocking", "status": "open",
        })
        events.emit("system", "integrity_blocked",
                    f"{issue['claim']} 复核失真，已阻断", object_type="objection",
                    object_id=board.objections[-1]["id"], version=board.version)
    _dedupe_blocking_objections(board, events)
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "guard", "round": board.round})

    # ---------- 人工裁决（可选） ----------
    for objection_id, decision in (resolutions or {}).items():
        board.resolve_objection(objection_id, decision)
        events.emit("human", "objection_resolved", f"{objection_id} 由人工裁决：{decision}",
                    object_type="objection", object_id=objection_id, version=board.version)

    # ---------- 收敛前：问题分诊，非阻断项先内部裁决 ----------
    triage_questions(board, out_dir=target, events=events)
    ask_human("收敛前")

    for row in board.open_questions:
        answer = (answers or {}).get(row["id"], "").strip()
        if not answer or row.get("resolution"):
            continue
        board.resolve_question(row["id"], answer, owner="human")
        board.add_decision(scope=f"澄清 {row['id']}", choice=answer,
                           reason="人工答复", decider="human")
        events.emit("human", "question_answered", f"{row['id']}：{answer}",
                    object_type="question", object_id=row["id"], version=board.version)

    # ---------- 收敛判定与 Proposal ----------
    board.divergence = divergence_map(board)
    termination = evaluate_termination(board, max_rounds=max_rounds,
                                       threshold=threshold,
                                       rounds_without_new=rounds_without_new)
    board.set_termination(termination)
    consensus = consensus_from(board, termination)
    board.set_consensus(consensus["state"], consensus["reason"])
    board.stage = "proposal"
    events.emit("host", "consensus_decided",
                f"共识状态：{consensus['state']}（{consensus['reason']}）",
                object_type="run", object_id=run_id, version=board.version)
    say(f"阶段 7/7 收敛判定：{consensus['state']} —— {consensus['reason']}")

    proposal = render_proposal(board, run_id=run_id, created_at=created_at,
                               agent_name=agent.name)
    proposal_path = target / "proposal.md"
    proposal_path.write_text(proposal, encoding="utf-8")
    (target / "blackboard.json").write_text(
        json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
    (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")

    opinions = key_opinions(board)
    opinion_counts = dict(Counter(row["status"] for row in opinions))
    report = {
        "run_id": run_id,
        "out_dir": str(target),
        "proposal": str(proposal_path),
        "counts": {
            "claims": len(board.claims),
            "assumptions": len(board.assumptions),
            "objections": len(board.objections),
            "blocking": len(board.unresolved_blocking()),
            "options": len(board.options),
            "open_questions": len([row for row in board.open_questions
                                   if not row["resolution"]]),
            "rounds": termination.get("round", board.round - 1),
        },
        "termination": {"reason": termination["reason"], "label": termination["label"],
                        "support": termination["support"]},
        "support": option_support(board),
        "consensus": board.snapshot()["consensus"],
        "opinions": opinion_counts,
        "warnings": warnings,
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": idea, "constraints": board.constraints,
                    "created_at": created_at, "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return RunResult(run_id=run_id, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)
