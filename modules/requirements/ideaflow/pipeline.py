"""阶段编排：想法 → 澄清 → 发散 → 批判 → 回应 → 整合 → 签署 → 收敛 → Proposal。

分工遵循文档第一部分 1.3：阶段路由、轮次循环与终止判断由代码控制，
模型只负责生成阶段内容；任何模型输出都要经过契约校验才能写入黑板。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .agents import Agent, MockAgent, isolated_context
from .blackboard import Blackboard, EventLog, _question_key, now_iso
from .contracts import ContractError, has_confirmed_answer, validate_stances, validate_synthesis
from .convergence import (consensus_from, divergence_map, evaluate_termination,
                          integrity_issues, key_opinions, needs_counterexample,
                          option_support)
from .proposal import render_proposal
from .triage import is_blocking, merge_duplicates, triage_questions
from .human_gate import (gate_cover_from_answers, gate_failure_message,
                         prepare_human_gate, apply_gate_answers)
from .gate_ledger import GateLedger
from .question_gate import PUBLIC_GUIDANCE, audit_human_gate, reviewed_question
from .replay import append as append_replay
from .roles import DISCUSSION_ROLES, SYNTHESIZER, role_card
from .snapshot import reconcile_discussion_answers
from .storage import replace_with_retry

PUBLIC_QUESTION_FIELDS = ("id", "text", "blocking", "consequence", "options", "resolution")
PUBLIC_DECISION_FIELDS = ("id", "scope", "choice", "reason", "based_on", "decider")


def _public_questions(rows):
    """只暴露产品问题本身，不暴露 review_error/triage/repair 等内部诊断。"""
    return [{key: deepcopy(row.get(key)) for key in PUBLIC_QUESTION_FIELDS if key in row}
            for row in rows]


def _public_decisions(rows):
    """只暴露已形成的决定，不暴露内部字段。"""
    return [{key: deepcopy(row.get(key)) for key in PUBLIC_DECISION_FIELDS if key in row}
            for row in rows]


def _unanswered_questions(rows):
    """已回答的问题不再作为“待问”抛给后续角色，答案只通过决定列表传递。"""
    return _public_questions([row for row in rows if not row.get("resolution")])


def _diverge_context(idea, constraints, decisions):
    """发散阶段所有角色共享同一份冻结上下文。"""
    return {**isolated_context(idea, constraints), "decisions": _public_decisions(decisions)}


def _technical_errors(board):
    rows = board.open_questions + board.objections
    return [row for row in rows if row.get("triage") == "technical_error"]


def _technical_error_message(rows: list[dict[str, Any]]) -> str:
    """技术故障对外只给一条信息：这不是用户要回答的业务问题。"""
    ids = "、".join(row["id"] for row in rows[:8])
    more = "…" if len(rows) > 8 else ""
    return (f"内部整理失败（{len(rows)} 项：{ids}{more}）。"
            "这些不是需要你回答的业务问题；点「重试」会复用已完成的讨论继续整理。")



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


def clarify_questions(idea: str, constraints: list[str] | None = None,
                      agent: Agent | None = None) -> list[dict[str, Any]]:
    """只跑需求分析的首轮澄清，供 Web 端在正式生成前收集人工答复。"""
    if not idea.strip():
        raise ContractError("EMPTY_IDEA", "想法不能为空", "idea")
    agent = agent or MockAgent()
    board = Blackboard(idea, constraints)
    raw = agent.respond("clarify", role_card("ba"), isolated_context(idea, board.constraints))
    board.add_role_output(raw, role_id="ba", stage="clarify")
    triage_questions(board)
    events = EventLog()
    prepare_human_gate(board, agent, events)
    audit_human_gate(board, agent, events)
    pending = {item["id"] for item in _pending_items(board, {}, reviewed=True)}
    if not pending and _technical_errors(board):
        raise ContractError("TECHNICAL_ERROR", _technical_error_message(_technical_errors(board)), "discussion")
    return [row for row in board.open_questions if row["id"] in pending]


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
    """信息不足时只留自定义输入，不编造业务答案。"""
    return []


def _clarify_options(text: str) -> list[dict[str, str]]:
    """按题目性质给选项：显式候选照抄，是/否题只给是/否，其余只留自定义。"""
    value = str(text or "").strip()
    if not value:
        return []
    if re.search(r"[，,；;].*(?:主要使用场景|另外|同时还)", value):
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
        values = [re.sub(r"^.{1,24}?(?:应|需要|必须)(?:支持|采用|使用|接受|允许)", "", item) for item in values]
        values = [_strip_inline_question(item) for item in values]
        values = [re.sub(r"^.*?希望", "", item).strip() if "希望" in item else item
                  for item in values]
        values = [re.sub(r"^.*?是否(?:主要)?(?:为|是)?", "", item).strip()
                  for item in values]
        values = [re.sub(r"^(?:是否|要不要|能否|需不需要)?(?:首版)?"
                         r"(?:输入格式|输入形式|格式)?"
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
    """只使用讨论整理后的问题，不按技术关键词改写业务范围。"""
    return {"text": row["text"], "options": row.get("options", []),
            "original": row.get("original", row["text"])}


def _pending_items(board: Blackboard, answers: dict[str, str] | None, *, reviewed=False) -> list[dict[str, Any]]:
    """只公开已验证的人工题，主项和必要子项仍受阻断门约束。"""
    merge_duplicates(board)
    answered = {key for key, value in (answers or {}).items() if str(value or "").strip()}
    blocking: list[dict[str, Any]] = []
    optional: list[dict[str, Any]] = []
    for row in board.open_questions + board.unresolved_blocking():
        if (not row.get("human_ready") or row.get("resolution") or row["id"] in answered
                or row.get("clarification_deferred")
                or row.get("duplicate_of") or row.get("gate_children")
                or row.get("triage") in {"needs_discussion", "contract_repair_failed", "technical_error", "technical_deferred"}):
            continue
        if reviewed and not reviewed_question(row):
            continue
        objection = row["id"].startswith("OBJ-")
        item = {"kind": "objection" if objection else "question",
                "id": row["id"], "text": row["text"], "blocking": is_blocking(row),
                "source": row.get("source", "discussion"),
                "round": int(row.get("round") or board.round),
                "options": list(row["options"]) if row.get("options") is not None else [],
                "if_undecided": "阻断不解除，讨论无法收敛" if is_blocking(row) else "保持待定"}
        item.update({field: row[field] for field in PUBLIC_GUIDANCE if row.get(field)})
        if row.get("repair_fallback"):
            item["repair_fallback"] = True
        if objection:
            item.update(_human_objection(row), severity=row["severity"],
                        consequence=row.get("consequence", ""))
        (blocking if item["blocking"] else optional).append(item)
    return blocking + optional


def save_checkpoint(target: Path, board: Blackboard, events: EventLog, *,
                    idea: str, constraints: list[str], answers: dict[str, str],
                    options: list[dict[str, Any]], max_rounds: int, threshold: float,
                    created_at: str, agent_name: str,
                    warnings: list[dict[str, Any]],
                    resolutions: dict[str, str] | None = None) -> Path:
    """最终门前落盘；恢复入口只加载这一份状态，不重跑已完成阶段。"""
    payload = {
        "schema_version": 1,
        "stage": board.stage,
        "idea": idea,
        "constraints": list(constraints),
        "answers": dict(answers),
        "resolutions": dict(resolutions or {}),
        "options": deepcopy(options),
        "max_rounds": max_rounds,
        "threshold": threshold,
        "created_at": created_at,
        "agent_name": agent_name,
        "warnings": deepcopy(warnings),
        "board": board.snapshot(),
        "events": deepcopy(events.events),
    }
    path = target / "checkpoint.json"
    tmp = target / "checkpoint.json.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    replace_with_retry(tmp, path)
    return path


def require_resolved_blockers(board: Blackboard) -> None:
    technical = _technical_errors(board)
    if technical:
        raise ContractError("TECHNICAL_ERROR", _technical_error_message(technical),
                            "discussion")
    rows = {row["id"]: row for row in board.open_questions + board.objections}

    def unanswered(identifier: str, visited: frozenset[str] = frozenset()) -> set[str]:
        row = rows.get(identifier)
        if not row or identifier in visited:
            return {identifier}
        path = visited | {identifier}
        if row.get("duplicate_of"):
            return unanswered(row["duplicate_of"], path)
        missing_children = set()
        for child in row.get("gate_children", []):
            missing_children.update(unanswered(child, path))
        if missing_children:
            return missing_children
        return set() if row.get("resolution") and row.get("status") != "open" else {identifier}

    missing = set()
    for row in rows.values():
        if is_blocking(row):
            missing.update(unanswered(row["id"]))
    if missing:
        raise ContractError("UNRESOLVED_BLOCKING",
                            "仍有未解决的阻断：" + "、".join(sorted(missing)), "discussion")


def run(idea: str, *, constraints: list[str] | None = None,
        out_dir: str | Path = "runs", agent: Agent | None = None,
        answers: dict[str, str] | None = None,
        resolutions: dict[str, str] | None = None,
        max_rounds: int = 2, threshold: float = 0.7,
        progress: Progress | None = None,
        on_progress_event: Callable[[dict[str, Any]], None] | None = None,
        wait_if_paused: Callable[[], None] | None = None,
        await_answers: bool = False,
        on_checkpoint: Callable[[str, str], None] | None = None,
        answer_gate: AnswerGate | None = None,
        replay_root: Path | None = None,
        on_run_dir: Callable[[Path], None] | None = None,
        cache_path: str | Path | None = None,
        target_dir: str | Path | None = None,
        gate_ledger_path: str | Path | None = None,
        handoff_to_spec: bool = False) -> RunResult:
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
        if event["type"] == "substage_end":
            substage = event["substage"]
            completed_substages.add(substage)
            record_discussion(f"{substage}_completed", f"{substage} · 第 {board.round} 轮", substage)
        if on_progress_event:
            on_progress_event(event)
    warnings: list[dict[str, Any]] = []
    cache_file = Path(cache_path) if cache_path else None
    cache: dict[str, Any] = {}
    if cache_file and cache_file.is_file():
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cache = {}
    pending_cache: dict[int, str] = {}

    def cache_key(stage: str, role_id: str, context: dict[str, Any]) -> str:
        payload = {"stage": stage, "role": role_id, "round": board.round,
                   "context": context}
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    def save_cache() -> None:
        if cache_file is None:
            return
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_name(cache_file.name + ".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        replace_with_retry(tmp, cache_file)

    def remember(stage: str, role_id: str, context: dict[str, Any],
                 raw: dict[str, Any] | None) -> None:
        """契约校验通过后才落缓存，失败或半成品输出不参与重放。"""
        if cache_file is None or raw is None:
            return
        cache[cache_key(stage, role_id, context)] = raw
        save_cache()

    def replay(stage: str, role_id: str, context: dict[str, Any]) -> dict[str, Any] | None:
        return cache.get(cache_key(stage, role_id, context))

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
        key = cache_key(stage, role.id, context)
        if key in cache:
            raw = cache[key]
            emit_progress({
                "type": "role_done", "phase": "discussion", "substage": board.stage,
                "role": role.id, "round": board.round,
            })
            return raw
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
        if raw is not None:
            pending_cache[id(raw)] = key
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
            key = pending_cache.pop(id(raw), None)
            if key:
                cache[key] = raw
                save_cache()
        except ContractError as error:
            pending_cache.pop(id(raw), None)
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


    workers = int(os.getenv("IDEAFLOW_ROLE_WORKERS", "3") or "3")

    def respond_all(stage: str, entries: list[tuple[Any, dict[str, Any]]]) -> list[dict[str, Any] | None]:
        """同一阶段内互不依赖的角色并发调用；按输入顺序返回，缓存与提交仍在主线程。"""
        raws: list[dict[str, Any] | None] = [None] * len(entries)
        keys: list[str | None] = [None] * len(entries)
        misses: list[int] = []
        for index, (role, context) in enumerate(entries):
            emit_progress({"type": "role_start", "phase": "discussion",
                           "substage": board.stage, "role": role.id,
                           "round": board.round})
            key = cache_key(stage, role.id, context)
            if key in cache:
                raws[index] = cache[key]
                emit_progress({"type": "role_done", "phase": "discussion",
                               "substage": board.stage, "role": role.id,
                               "round": board.round})
            else:
                keys[index] = key
                misses.append(index)

        def call(index: int):
            role, context = entries[index]
            try:
                return agent.respond(stage, role, context), None
            except ContractError as error:
                return None, error

        def record_outcome(index, outcome):
            raw, error = outcome
            role = entries[index][0]
            if error is not None:
                warn(stage, role, error)
                emit_progress({"type": "role_failed", "phase": "discussion",
                               "substage": board.stage, "role": role.id,
                               "round": board.round})
                return
            raws[index] = raw
            if raw is not None:
                pending_cache[id(raw)] = keys[index]
            emit_progress({"type": "role_done", "phase": "discussion",
                           "substage": board.stage, "role": role.id,
                           "round": board.round})
            if stage == "review":
                say(f"  · 整合复核：{role.name}已返回")

        if misses:
            if (workers > 1 and len(misses) > 1) or stage == "review":
                with ThreadPoolExecutor(max_workers=max(1, min(workers, len(misses)))) as pool:
                    pending = {pool.submit(call, index): index for index in misses}
                    while pending:
                        done, _ = wait(pending, timeout=15 if stage == "review" else None,
                                       return_when=FIRST_COMPLETED)
                        for future in done:
                            record_outcome(pending.pop(future), future.result())
                        if stage == "review" and pending:
                            names = "、".join(entries[index][0].name for index in sorted(pending.values()))
                            say(f"  · 整合复核：{len(entries) - len(pending)}/{len(entries)} 已返回，待返回 {names}")
            else:
                for index in misses:
                    record_outcome(index, call(index))
        return raws
    created_at = now_iso()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if target_dir is not None:
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        run_id = target.name
    else:
        run_id = f"{stamp}-{slugify(idea)}"
        target = Path(out_dir) / run_id
        suffix = 2
        while target.exists():  # 同一秒内多次运行也不覆盖旧结果
            target = Path(out_dir) / f"{run_id}-{suffix}"
            suffix += 1
        run_id = target.name
        target.mkdir(parents=True, exist_ok=False)
    if on_run_dir is not None:
        on_run_dir(target)
    if hasattr(agent, "bind_run"):
        agent.bind_run(target)

    board = Blackboard(idea, constraints)
    events = EventLog()
    events.emit("system", "run_created",
                f"实例创建，角色实现 {agent.name}，约束 {len(board.constraints)} 条",
                object_type="run", object_id=run_id, version=board.version)

    replay_target = replay_root or target
    if replay_root is None and not (target / "replay.jsonl").exists():
        append_replay(target, "discussion", "run_created", "收到原始需求",
                      idea=idea, constraints=board.constraints)
    if replay_root is None:
        emit_progress({"type": "replay_available", "run_id": run_id})
    completed_substages: set[str] = set()
    replay_answers: dict[str, dict] = {}

    def record_discussion(action, summary, substage=None, *, pending=None):
        state = board.snapshot()
        discussion = {key: state[key] for key in (
            "stage", "round", "claims", "assumptions", "objections", "responses", "options",
            "stances", "decisions", "open_questions", "termination", "consensus") if key in state}
        discussion["events"] = events.events[-50:]
        discussion["stages"] = [{"key": key, "done": True} for key in sorted(completed_substages)]
        discussion["roles"] = [
            {"id": role.id, "name": role.name,
             "claims": sum(row.get("role") == role.id for row in board.claims),
             "objections": sum(row.get("role") == role.id for row in board.objections),
             "stances": len(board.stances.get(role.id, {})),
             "participated": any(row.get("role") == role.id for row in board.claims)}
            for role in DISCUSSION_ROLES
        ]
        blocking = sum(is_blocking(row) and not (row.get("resolution") or row.get("duplicate_of")
                                                or row.get("gate_children"))
                       for row in board.open_questions + board.unresolved_blocking())
        append_replay(replay_target, "discussion", action, summary, discussion=discussion,
                      counts={"claims": len(board.claims), "questions": len(board.open_questions),
                              "blocking": blocking},
                      substage=substage or board.stage, round=board.round,
                      pending_questions=pending or [], answered_questions=list(replay_answers.values()))

    ledger_path = Path(gate_ledger_path) if gate_ledger_path else target / "gate_ledger.json"
    gate = GateLedger.load(ledger_path)

    def persist_gate() -> None:
        (target / "blackboard.json").write_text(
            json.dumps(board.snapshot(), ensure_ascii=False, indent=2), encoding="utf-8")
        (target / "events.jsonl").write_text(events.to_jsonl() + "\n", encoding="utf-8")
        gate.save()

    def apply_confirmed_discussion_answers() -> dict[str, list[str]]:
        closed = reconcile_discussion_answers(board) if handoff_to_spec else {}
        for item_id in closed:
            gate.mark(item_id, "resolved")
        if closed:
            events.emit("host", "discussion_answers_applied",
                        f"已用人工答复关闭 {len(closed)} 项讨论事项", version=board.version)
        return closed

    def review_human_items(*, final: bool) -> None:
        triage_questions(board, events=events)
        say("开始问题收敛：复用已有答案、合并问题并处理可由讨论解决的条目")
        prepare_human_gate(board, agent, events, persist=persist_gate, final=final,
                           ledger=gate, progress=say)
        apply_gate_answers(board, answers)
        if final:
            apply_confirmed_discussion_answers()
        gate_cover_from_answers(board, gate)
        say("开始人工问题独立复核：检查语义重复、提问必要性和可答性")
        audit_human_gate(board, agent, events, persist=persist_gate, ledger=gate,
                         respond=safe_respond, progress=say,
                         on_validated=lambda context, raw: remember("question_audit", "ba", context, raw))
        triage_questions(board, out_dir=target, events=events)
        gate_cover_from_answers(board, gate)
        persist_gate()
        say("问题收敛与人工问题复核处理结束")
        if gate.failures() or _technical_errors(board):
            say("部分条目还需内部处理，已通过复核的人工问题可以先回答。")

    def ask_human(stage_label: str, *, final: bool, prepared: bool = False) -> None:
        """把待处理的阻断项与待澄清问题交给人工，等答复后再继续。

        回调只负责等人；收到什么由这里落到黑板上：澄清问题进答复表，
        阻断异议按人工裁决关闭。没有开启等待时不打扰调用方。
        """
        if not prepared:
            review_human_items(final=final)
        apply_gate_answers(board, answers)
        if final:
            apply_confirmed_discussion_answers()
        gate_cover_from_answers(board, gate)
        items = _pending_items(board, answers, reviewed=True)
        if not final and (gate.failures() or _technical_errors(board)):
            say("首轮未能审核的条目保留到讨论收尾，再结合讨论结果处理。")
        if await_answers and answer_gate and items:
            blocking = sum(item["blocking"] for item in items)
            say(f"等待人工处理：{stage_label} {len(items)} 项（阻断 {blocking} 项）")
            events.emit("human", "questions_pending",
                        f"等待人工处理 {len(items)} 项（阻断 {blocking} 项）",
                        object_type="run", object_id=run_id, version=board.version)
            record_discussion("questions_pending", f"等待人工答复 {len(items)} 项", pending=items)
            if on_checkpoint:
                if final:
                    checkpoint_gate()
                on_checkpoint("req_discussion_gate", stage_label)
            received = answer_gate(items) or {}
            by_id = {item["id"]: item for item in items}
            for item_id, value in received.items():
                text = str(value or "").strip()
                item = by_id.get(item_id)
                if not text or item is None or (final and not has_confirmed_answer(text)):
                    continue
                replay_answers[item_id] = {"question_id": item_id, "answer": text,
                                           "text": item["text"], "created_at": now_iso()}
                if item["kind"] == "objection":
                    board.resolve_objection(item_id, text)
                    events.emit("human", "objection_resolved",
                                f"{item_id} 由人工裁决：{text}",
                                object_type="objection", object_id=item_id,
                                version=board.version)
                else:
                    answers[item_id] = text
            apply_gate_answers(board, answers)
            if final:
                apply_confirmed_discussion_answers()
            gate_cover_from_answers(board, gate)
            triage_questions(board, out_dir=target, events=events)
            persist_gate()
            if any(identifier in by_id and str(value or "").strip() for identifier, value in received.items()):
                remaining = [item for item in items if item["id"] not in replay_answers]
                record_discussion("answers_submitted", "人工答复已提交", pending=remaining)
            unanswered = [item["id"] for item in items if item["blocking"]
                          and (not has_confirmed_answer(received.get(item["id"])) if final
                               else not str(received.get(item["id"]) or "").strip())]
            if unanswered:
                raise ContractError("UNRESOLVED_BLOCKING",
                                    "仍需人工裁决：" + "、".join(unanswered), "discussion")
            if received.get("__timeout__") == "1":
                say("可选问题等待超时，继续处理")
            else:
                say("收到人工答复，整理规格输入" if final and handoff_to_spec else "收到人工答复，继续讨论")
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
            blocking = [row for row in board.open_questions[before:] if row.get("blocking")]
            for row in board.open_questions[before:]:
                answer = (answers or {}).get(row["id"], "").strip()
                if answer:
                    replay_answers[row["id"]] = {"question_id": row["id"], "answer": answer,
                                                  "text": row["text"], "created_at": now_iso()}
                    board.resolve_question(row["id"], answer, owner="human")
                    board.add_decision(scope=f"澄清 {row['id']}", choice=answer,
                                       reason="人工答复", decider="human")
            events.emit("ba", "clarify_questions", f"提出 {len(blocking)} 个阻断问题",
                        object_type="blackboard", object_id=run_id, version=board.version)

    # 首轮澄清同样查依据，并整理待答项。
    ask_human("首轮澄清", final=False)

    for row in board.open_questions:
        if (not await_answers and isinstance(agent, MockAgent)
                and row.get("blocking") and row.get("human_ready")
                and not row.get("duplicate_of") and not row.get("resolution")):
            board.resolve_question(row["id"], "未知，按假设继续", owner="human:assumed")
            board.add_decision(scope=f"澄清 {row['id']}", choice="未知，按假设继续",
                               reason="未答复，按文档约定标记为假设继续",
                               decider="human:assumed")
            events.emit("human:assumed", "question_skipped",
                        f"{row['id']} 未答复，按假设继续", object_type="question",
                        object_id=row["id"], version=board.version)
    apply_gate_answers(board, answers)
    board.checkpoint("clarify")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "clarify", "round": 0})

    # ---------- 阶段 2：独立发散（互不可见） ----------
    board.stage = "diverge"
    board.round = 1
    events.stage = "diverge"
    events.round = 1
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "diverge", "round": 1})
    say("阶段 2/7 独立发散：6 个角色并行、互不可见")
    diverge_context = _diverge_context(idea, board.constraints, board.decisions)
    raws = respond_all("diverge", [(role, deepcopy(diverge_context))
                                   for role in DISCUSSION_ROLES])
    for role, raw in zip(DISCUSSION_ROLES, raws):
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
        known_objections = {(row["target"], _question_key(row["text"]), row["severity"])
                            for row in board.objections}
        say(f"  · 批判：6 个角色并发，第 {round_no} 轮")
        raws = respond_all("critique", [
            (role, deepcopy({"idea": idea, "constraints": board.constraints,
                             "claims": view}))
            for role in DISCUSSION_ROLES
        ])
        for role, raw in zip(DISCUSSION_ROLES, raws):
            if raw is None:
                continue
            output = safe_output("critique", role, raw)
            if output is None:
                continue
            fresh = {(row["target"], _question_key(row["text"]), row["severity"])
                     for row in output["objections"]}
            new_objections += len(fresh - known_objections)
            known_objections.update(fresh)
        merge_duplicates(board, events)
        events.emit("host", "round_critique",
                    f"第 {round_no} 轮新增 {new_objections} 条异议",
                    object_type="run", object_id=run_id, version=board.version)
        emit_progress({"type": "substage_end", "phase": "discussion", "substage": "critique", "round": round_no})

        board.divergence = divergence_map(board)
        board.stage = "respond"
        events.stage = "respond"
        emit_progress({"type": "substage_start", "phase": "discussion", "substage": "respond", "round": round_no})
        pending = [row for row in board.open_objections() if not row.get("duplicate_of")]
        entries = []
        for role in DISCUSSION_ROLES:
            mine = [row for row in pending
                    if board.claim_by_id(row["target"])["role"] == role.id]
            if not mine:
                continue
            payload = [{"id": row["id"], "target": row["target"],
                        "target_role": role.id, "text": row["text"],
                        "severity": row["severity"],
                        "divergence": board.divergence.get(row["id"], "")} for row in mine]
            entries.append((role, deepcopy({"idea": idea, "objections": payload,
                                            "round": round_no, "constraints": board.constraints,
                                            "open_questions": _unanswered_questions(board.open_questions),
                                            "decisions": _public_decisions(board.decisions)})))
        raws = respond_all("respond", entries)
        for (role, _payload), raw in zip(entries, raws):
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
    synthesis_context = deepcopy({"idea": idea, "constraints": board.constraints,
                                  "claims": view, "open_questions": _unanswered_questions(board.open_questions),
                                  "decisions": _public_decisions(board.decisions),
                                  "objections": board.objections})
    try:
        raw = replay("synthesize", SYNTHESIZER.id, synthesis_context)
        if raw is None:
            raw = agent.respond("synthesize", SYNTHESIZER, synthesis_context)
        synthesis = validate_synthesis(raw, known_claims={row["id"] for row in board.claims})
    except Exception:
        emit_progress({"type": "role_failed", "phase": "discussion", "substage": "synthesize", "role": SYNTHESIZER.id, "round": board.round})
        raise
    remember("synthesize", SYNTHESIZER.id, synthesis_context, raw)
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
    for question in synthesis["open_questions"]:
        fields = question if isinstance(question, dict) else {"text": question}
        row = board.add_question(fields["text"], source="synthesizer",
                                 blocking=fields.get("blocking", False))
        if "blocking" in fields:
            row["blocking_declared"] = fields["blocking"]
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
    entries = [(role, deepcopy({"idea": idea, "options": option_view}))
               for role in DISCUSSION_ROLES]
    say("  · 签署：6 个角色并发…")
    raws = respond_all("sign", entries)
    for (role, _context), raw in zip(entries, raws):
        if raw is None:
            continue
        try:
            signed = validate_stances(raw, role_id=role.id,
                                      known_options={row["id"] for row in board.options})
        except ContractError as error:
            warn("sign", role, error)
            emit_progress({"type": "role_failed", "phase": "discussion", "substage": "sign", "role": role.id, "round": board.round})
            continue
        remember("sign", role.id, {"idea": idea, "options": option_view}, raw)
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
    entries = []
    for role in DISCUSSION_ROLES:
        own = [{"id": row["id"], "text": row["text"], "evidence": row["evidence"]}
               for row in board.claims if row["role"] == role.id]
        if not own:
            continue
        entries.append((role, deepcopy({"claims": own, "adopted": adopted,
                                        "not_adopted": not_adopted})))
    if entries:
        say("  · 复核：有主张的角色并发…")
    raws = respond_all("review", entries)
    for (role, _context), raw in zip(entries, raws):
        if raw is None:
            continue
        review_output = safe_output("review", role, raw)
        if review_output is None:
            continue
        own = [{"id": row["id"]} for row in board.claims if row["role"] == role.id]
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
            "integrity_claim": issue["claim"],
            "text": f"整合复核发现主张被{issue['verdict']}：{issue['note']}",
            "consequence": "方案与讨论结论不一致，须修订后再确认",
            "severity": "blocking", "status": "open",
        })
        events.emit("system", "integrity_blocked",
                    f"{issue['claim']} 复核失真，已阻断", object_type="objection",
                    object_id=board.objections[-1]["id"], version=board.version)
    merge_duplicates(board, events)
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "guard", "round": board.round})

    # ---------- 人工裁决（可选） ----------
    for objection_id, decision in (resolutions or {}).items():
        board.resolve_objection(objection_id, decision)
        events.emit("human", "objection_resolved", f"{objection_id} 由人工裁决：{decision}",
                    object_type="objection", object_id=objection_id, version=board.version)

    # ---------- 收敛前：分诊并交人处理仍未解决的阻断 ----------
    def checkpoint_gate():
        save_checkpoint(target, board, events, idea=idea, constraints=board.constraints,
                        answers=answers, options=board.options, max_rounds=max_rounds,
                        threshold=threshold, created_at=created_at, agent_name=agent.name,
                        warnings=warnings, resolutions=resolutions)

    checkpoint_gate()
    before_tail = set(replay_answers)
    try:
        ask_human("收尾澄清", final=True)
        direct_handoff = handoff_to_spec and bool(set(replay_answers) - before_tail or resolutions)
        if direct_handoff:
            board.stage = "clarified"
        checkpoint_gate()
        if not direct_handoff and (gate.failures() or _technical_errors(board)):
            raise ContractError("TECHNICAL_ERROR", gate_failure_message(gate.failures()) if gate.failures()
                                else _technical_error_message(_technical_errors(board)), "discussion")
    except ContractError:
        checkpoint_gate()
        raise

    apply_gate_answers(board, answers)
    if apply_confirmed_discussion_answers():
        gate_cover_from_answers(board, gate)
        checkpoint_gate()
    triage_questions(board, out_dir=target, events=events)
    persist_gate()

    # ---------- 收敛判定与 Proposal ----------
    if await_answers and not direct_handoff:
        require_resolved_blockers(board)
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
    record_discussion("discussion_completed", "讨论和人工裁决已归档")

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
        "direct_spec_handoff": direct_handoff,
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": idea, "constraints": board.constraints,
                    "created_at": created_at, "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if on_checkpoint and not handoff_to_spec:
        on_checkpoint("req_discussion_done", "讨论完成")
    return RunResult(run_id=run_id, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)
