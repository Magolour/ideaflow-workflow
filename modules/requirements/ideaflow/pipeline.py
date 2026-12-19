"""阶段编排：想法 → 澄清 → 发散 → 批判 → 回应 → 整合 → 签署 → 收敛 → Proposal。

分工遵循文档第一部分 1.3：阶段路由、轮次循环与终止判断由代码控制，
模型只负责生成阶段内容；任何模型输出都要经过契约校验才能写入黑板。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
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
from .roles import ALL_ROLES, DISCUSSION_ROLES, SYNTHESIZER, role_card, role_doc_versions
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


def _collect_changed_paths(before, after, prefix="") -> list[str]:
    if type(before) is not type(after):
        return [prefix or "root"]
    if isinstance(before, dict):
        changed: list[str] = []
        for key in sorted(set(before) | set(after)):
            child = f"{prefix}.{key}" if prefix else str(key)
            if key not in before or key not in after:
                changed.append(child)
            else:
                changed.extend(_collect_changed_paths(before[key], after[key], child))
        return changed
    if isinstance(before, list):
        changed = []
        for index in range(max(len(before), len(after))):
            child = f"{prefix}[{index}]"
            if index >= len(before) or index >= len(after):
                changed.append(child)
            else:
                changed.extend(_collect_changed_paths(before[index], after[index], child))
        return changed
    return [] if before == after else [prefix or "root"]


def _repair_scope_from_error(error_detail: dict[str, Any],
                             previous_raw: Any) -> str | None:
    """字段级修复只允许改动错误字段及明确关联的容器。"""
    if (not isinstance(previous_raw, dict)
            or not isinstance(previous_raw.get("product"), dict)
            or not isinstance(previous_raw.get("requirements"), list)):
        return None
    path = str(error_detail.get("field_path") or "").strip()
    if not path:
        return None
    match = re.match(r"requirements\[(\d+)\]\.decisions(?:$|\[|\.)", path)
    if match:
        return f"requirements[{match.group(1)}].decisions"
    match = re.match(r"requirements\[(\d+)\]\.([A-Za-z_][A-Za-z0-9_]*)", path)
    if match:
        return f"requirements[{match.group(1)}].{match.group(2)}"
    if path.startswith("product.delivery_contract"):
        return "product.delivery_contract"
    match = re.match(r"product\.([A-Za-z_][A-Za-z0-9_]*)", path)
    if match:
        return f"product.{match.group(1)}"
    if path in {"requirements", "product"}:
        return path
    return None


def _path_tokens(path: str) -> list[Any]:
    tokens: list[Any] = []
    for name, index in re.findall(r"([A-Za-z_][A-Za-z0-9_-]*)|\[(\d+)\]", path):
        tokens.append(int(index) if index else name)
    return tokens


def _get_by_path(data: Any, path: str) -> Any:
    current = data
    for token in _path_tokens(path):
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and isinstance(token, int) and 0 <= token < len(current):
            current = current[token]
        else:
            return None
    return current


def _set_by_path(data: Any, path: str, value: Any) -> bool:
    tokens = _path_tokens(path)
    if not tokens:
        return False
    current = data
    for token in tokens[:-1]:
        if isinstance(current, dict) and token in current:
            current = current[token]
        elif isinstance(current, list) and isinstance(token, int) and 0 <= token < len(current):
            current = current[token]
        else:
            return False
    last = tokens[-1]
    if isinstance(current, dict) and last in current:
        current[last] = value
        return True
    if isinstance(current, list) and isinstance(last, int) and 0 <= last < len(current):
        current[last] = value
        return True
    return False


def _repair_changed_paths(previous_raw: Any, candidate_raw: Any,
                          error_detail: dict[str, Any], *, idea: str,
                          constraints: list[str]) -> tuple[str | None, list[str]]:
    scope = _repair_scope_from_error(error_detail, previous_raw)
    if not scope or not isinstance(candidate_raw, dict):
        return scope, []
    previous_for_compare = deepcopy(previous_raw)
    error_path = str(error_detail.get("field_path") or "").strip()
    if error_path:
        candidate_value = _get_by_path(candidate_raw, error_path)
        if candidate_value is not None:
            _set_by_path(previous_for_compare, error_path, candidate_value)
    try:
        from .baseline import normalize_baseline_output
        previous_baseline = normalize_baseline_output(
            previous_for_compare, idea=idea, constraints=constraints)
        candidate_baseline = normalize_baseline_output(
            candidate_raw, idea=idea, constraints=constraints)
        changed = _collect_changed_paths(previous_baseline.content(),
                                         candidate_baseline.content())
    except ContractError:
        changed = _collect_changed_paths(previous_for_compare, candidate_raw)
    return scope, changed


def _path_within_scope(path: str, scope: str) -> bool:
    if not scope:
        return True
    return (path == scope or path.startswith(scope + ".")
            or path.startswith(scope + "[")
            or scope.startswith(path + ".") or scope.startswith(path + "["))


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
                    resolutions: dict[str, str] | None = None,
                    cache_path: str | Path | None = None) -> Path:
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
        "cache_path": str(cache_path) if cache_path else "",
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
        confirm_inputs: bool = False,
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
    import threading as _threading
    call_lock = _threading.RLock()
    call_stats: dict[str, Any] = {
        "total_calls": 0, "cache_hits": 0, "calls_by_stage": {},
        "format_repairs": 0, "business_repairs": 0,
    }
    baseline_ref: list[Any] = [None]

    def record_cache_hit() -> None:
        with call_lock:
            call_stats["cache_hits"] = int(call_stats["cache_hits"]) + 1

    def agent_call(stage: str, role: Any, context: dict[str, Any], *,
                   kind: str = "normal") -> dict[str, Any]:
        """所有需求阶段模型调用的唯一出口：由 pipeline 管理重试并计入总预算。"""
        params = dict(context)
        params["_retry_owner"] = "pipeline"
        with call_lock:
            call_stats["total_calls"] = int(call_stats["total_calls"]) + 1
            stages = call_stats["calls_by_stage"]
            stages[stage] = int(stages.get(stage, 0)) + 1
            if kind == "format":
                call_stats["format_repairs"] = int(call_stats["format_repairs"]) + 1
            elif kind in {"business", "verify", "diagnosis", "review_candidate"}:
                call_stats["business_repairs"] = int(call_stats["business_repairs"]) + 1
            if baseline_ref[0] is not None:
                sync_call_stats(baseline_ref[0].budget)
        return agent.respond(stage, role, params)

    def sync_call_stats(budget: dict[str, Any]) -> None:
        with call_lock:
            snapshot = {
                "total_calls": int(call_stats["total_calls"]),
                "cache_hits": int(call_stats["cache_hits"]),
                "calls_by_stage": dict(call_stats["calls_by_stage"]),
                "format_repairs": int(call_stats["format_repairs"]),
                "business_repairs": int(call_stats["business_repairs"]),
            }
        budget.update(snapshot)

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
        hit = cache.get(cache_key(stage, role_id, context))
        if hit is not None:
            record_cache_hit()
        return hit

    def error_payload(error: ContractError, *, stage: str,
                      source_version: Any = None) -> dict[str, Any]:
        payload = error.payload()
        payload["stage"] = payload.get("stage") or stage
        if payload.get("source_version") is None:
            payload["source_version"] = source_version
        return payload

    def warn(stage: str, role: Any, error: ContractError) -> None:
        entry = error_payload(error, stage=stage)
        warnings.append({"stage": stage, "role": role.id,
                         "code": error.code, "message": error.message,
                         "field_path": entry.get("field_path"),
                         "expected": entry.get("expected"),
                         "actual_type": entry.get("actual_type"),
                         "value": entry.get("value"),
                         "source_version": entry.get("source_version")})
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
            record_cache_hit()
            emit_progress({
                "type": "role_done", "phase": "discussion", "substage": board.stage,
                "role": role.id, "round": board.round,
            })
            return raw
        try:
            raw = agent_call(stage, role, context)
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

    def respond_all(stage: str, entries: list[tuple[Any, dict[str, Any]]],
                    *, kind: str = "normal") -> list[dict[str, Any] | None]:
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
                record_cache_hit()
                emit_progress({"type": "role_done", "phase": "discussion",
                               "substage": board.stage, "role": role.id,
                               "round": board.round})
            else:
                keys[index] = key
                misses.append(index)

        def call(index: int):
            role, context = entries[index]
            try:
                return agent_call(stage, role, context, kind=kind), None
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
            "stances", "decisions", "open_questions", "termination", "consensus",
            "baseline") if key in state}
        discussion["events"] = events.events[-50:]
        stage_order = ["clarify", "diverge", "baseline", "critique", "respond", "gate"]
        ordered_keys = [key for key in stage_order if key in completed_substages]
        ordered_keys.extend(sorted(key for key in completed_substages if key not in stage_order))
        discussion["stages"] = [{"key": key, "done": True} for key in ordered_keys]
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
    say("需求澄清：需求分析角色梳理目标、约束与待确认项")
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

    if confirm_inputs and await_answers and answer_gate and any(
            not row.get("resolution") and not row.get("duplicate_of") for row in blocking):
        ask_human("首轮澄清", final=False)

    # 讨论期间不再阻塞等待人工逐题答复：用户已提供的补充优先吸收，其余由统一政策自动决策并记录。
    for row in list(board.open_questions):
        if row.get("resolution") or row.get("duplicate_of"):
            continue
        answer = str((answers or {}).get(row["id"]) or "").strip()
        if answer:
            replay_answers[row["id"]] = {"question_id": row["id"], "answer": answer,
                                          "text": row["text"], "created_at": now_iso()}
            board.resolve_question(row["id"], answer, owner="human")
            board.add_decision(scope=f"澄清 {row['id']}", choice=answer,
                               reason="用户主动补充", decider="human")
        else:
            resolution = "按默认假设继续（讨论内自动决策，不阻塞）"
            board.resolve_question(row["id"], resolution, owner="system:policy")
            board.add_decision(scope=f"澄清 {row['id']}", choice=resolution,
                               reason="缺少用户独有事实时标为假设继续，由需求基线记录并复核",
                               decider="system:policy")
            events.emit("system:policy", "question_resolved",
                        f"{row['id']} 自动按默认假设继续", object_type="question",
                        object_id=row["id"], version=board.version)
    for row in replay_answers.values():
        answer = row["answer"].strip()
        if answer and answer not in board.constraints:
            board.constraints.append(answer)
    board.checkpoint("clarify")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "clarify", "round": 0})

    # ---------- 阶段 2：独立发散（互不可见） ----------
    board.stage = "diverge"
    board.round = 1
    events.stage = "diverge"
    events.round = 1
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "diverge", "round": 1})
    say("独立发散：6 个角色并行、互不可见")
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

    # ---------- 阶段 3—4：围绕同一份需求稿的审查—修订—复核闭环 ----------
    from .baseline import (Baseline, POLICY_TEXT, REQUIRED_REVIEW_ROLES,
                           normalize_baseline_output, normalize_constraint_review_output,
                           normalize_diagnosis_output, normalize_review_output,
                           normalize_revision_output, normalize_verify_output)
    from .constraints import shares_topic

    def link_issue_objection(issue: dict[str, Any]) -> str:
        claim = None
        text = f"{issue.get('text', '')} {issue.get('suggestion', '')}"
        for row in board.claims:
            if shares_topic(text, row.get("text", "")) or shares_topic(row.get("text", ""), text):
                claim = row
                break
        if claim is None and board.claims:
            claim = board.claims[0]
        obj_id = f"OBJ-{len(board.objections) + 1:03d}"
        board.objections.append({
            "id": obj_id, "role": issue.get("role", "system"),
            "round": int(issue.get("round") or board.round),
            "target": claim["id"] if claim else "",
            "text": issue.get("text", ""), "consequence": issue.get("consequence", ""),
            "severity": issue.get("severity", "major"), "status": "open",
            "issue_id": issue.get("id"), "requirement_id": issue.get("requirement_id", ""),
            "suggestion": issue.get("suggestion", ""),
        })
        issue["objection_id"] = obj_id
        return obj_id

    def sync_issue_objection(issue: dict[str, Any]) -> None:
        obj_id = issue.get("objection_id")
        row = next((x for x in board.objections if x.get("id") == obj_id), None)
        if row is None:
            return
        status = issue.get("status")
        if status == "resolved":
            refuted = any(r.get("issue_id") == issue["id"] and r.get("action") == "refute"
                          for r in baseline.revisions)
            outcome = "refute" if refuted else "accept"
            resolution = issue.get("resolution") or {}
            row["status"] = "resolved"
            row["outcome"] = outcome
            row["resolution"] = (f"反驳已复核：{resolution.get('note', '')}" if refuted
                                 else f"修订已复核：{resolution.get('note', '')}")
            revision = next((r for r in baseline.revisions
                             if r.get("id") == issue.get("revision_id")), None)
            row["response"] = {
                "role": issue.get("role"), "position": outcome,
                "argument": (revision or {}).get("reason") or row["resolution"],
                "evidence": "rule",
            }
        elif status == "deferred":
            row["status"] = "resolved"
            row["outcome"] = "deferred"
            row["resolution"] = (issue.get("resolution") or {}).get("detail", "移出本版")
            row["response"] = {"role": issue.get("role"), "position": "conditional",
                               "argument": row["resolution"], "evidence": "rule"}
        elif status == "blocked":
            row["status"] = "open"
            row["resolution"] = (issue.get("resolution") or {}).get("detail", "")

    board.stage = "critique"
    events.stage = "critique"
    board.round = 1
    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "baseline", "round": 0})
    say("需求初稿：生成结构化需求稿")
    baseline_context = deepcopy({
        "idea": idea, "constraints": board.constraints,
        "claims": _claims_view(board),
        "assumptions": [{"text": row.get("text"), "verify_by": row.get("verify_by")}
                        for row in board.assumptions],
        "decisions": _public_decisions(board.decisions),
        "answers": {key: row.get("answer") for key, row in replay_answers.items()},
    })
    emit_progress({"type": "role_start", "phase": "discussion", "substage": "critique",
                   "role": SYNTHESIZER.id, "round": 0})
    from .baseline import validate_initial_draft, _normalize_product
    baseline_attempts: list[dict[str, Any]] = []
    baseline = None
    baseline_calls = 0
    draft_error_message = ""
    for attempt in range(1, 4):
        attempt_context = deepcopy(baseline_context)
        last_error = baseline_attempts[-1] if baseline_attempts else {}
        if attempt > 1:
            previous_output = last_error.get("raw_output")
            if previous_output is not None:
                attempt_context["previous_parse_result"] = previous_output
                attempt_context["previous_raw_output"] = previous_output
            previous_detail = last_error.get("error_detail")
            if previous_detail:
                attempt_context["validation_error"] = previous_detail
                attempt_context["error_field_path"] = previous_detail.get("field_path")
                attempt_context["allowed_values"] = previous_detail.get("expected")
                attempt_context["repair_requirements"] = (
                    "只允许修改错误字段及明确关联的容器，其他需求、产品字段和理由不得改写；"
                    "修复后必须重新通过完整校验。")
            if last_error.get("mode") == "regenerate":
                attempt_context["repair_error"] = (
                    "重新生成完整结构化需求基线，保留业务含义，必须包含至少一条需求、"
                    "合法引用和一致的交付契约；不得返回空 requirements。上次错误："
                    + str(last_error.get("message") or last_error.get("error") or ""))
                attempt_context["regenerate"] = True
            else:
                attempt_context["repair_error"] = (
                    f"该次输出无效，正在修复字段：上次需求初稿无效（{last_error.get('code', '')}: "
                    f"{last_error.get('message', '')}；field="
                    f"{last_error.get('field_path', '')}；expected="
                    f"{last_error.get('expected', '')}；actual_type="
                    f"{last_error.get('actual_type', '')}）。只修正错误字段及明确关联字段，"
                    "保持其他业务内容不变，不得用空 requirements 兜底。")
        raw_baseline = None
        raw_text_output = None
        made_call = False
        pre_error_detail: dict[str, Any] = {}
        try:
            if attempt == 1:
                raw_baseline = replay("baseline", SYNTHESIZER.id, baseline_context)
            if raw_baseline is None:
                raw_baseline = agent_call(
                    "baseline", SYNTHESIZER, attempt_context,
                    kind="initial_draft" if attempt == 1 else "format")
                made_call = True
        except ContractError as error:
            if made_call:
                baseline_calls += 1
                made_call = False
            detail = error_payload(error, stage="baseline", source_version=0)
            cause = getattr(error, "cause", None)
            parse_result = getattr(error, "parse_result", None)
            if error.code == "LLM_BAD_OUTPUT" and isinstance(parse_result, dict):
                # 模型输出已解析，只是字段不合格：带着解析结果进入字段修复，
                # 不能仅因外层错误码是 LLM_BAD_OUTPUT 就整份重新生成。
                if isinstance(cause, dict) and cause:
                    detail = dict(cause)
                    detail["stage"] = "baseline"
                    detail["source_version"] = 0
                    if "field_path" not in detail:
                        detail["field_path"] = detail.get("path", "")
                detail["underlying_code"] = error.code
                pre_error_detail = detail
                raw_baseline = parse_result
                raw_text_output = getattr(error, "raw_output", None)
                say(f"  · 需求初稿该次输出无效，正在修复字段："
                    f"{detail.get('field_path') or '结构'}（{detail.get('code', '')}）")
            elif error.code in {"LLM_BAD_OUTPUT", "LLM_BAD_JSON"}:
                say(f"  · 需求初稿该次输出无效，正在修复字段："
                    f"输出无法解析（{error.code}）")
                baseline_attempts.append({
                    "attempt": attempt, "status": "invalid", "code": error.code,
                    "message": error.message, "path": getattr(error, "path", ""),
                    "field_path": detail.get("field_path") or "baseline",
                    "expected": "valid JSON object", "actual_type": "str",
                    "value": detail.get("value"),
                    "stage": "baseline", "source_version": 0,
                    "error_detail": detail,
                    "raw_text_output": getattr(error, "raw_output", None),
                    "mode": "regenerate", "raw_output": None,
                    "retry": {"what": "initial_draft_regenerate", "why": error.message,
                              "reused": ["idea", "constraints", "claims", "answers"]},
                })
                draft_error_message = f"{error.code}: {error.message}"
                continue
            else:
                warn("baseline", SYNTHESIZER, error)
                baseline_attempts.append({
                    "attempt": attempt, "status": "call_failed", "code": error.code,
                    "message": error.message, "path": getattr(error, "path", ""),
                    "field_path": detail.get("field_path"),
                    "expected": detail.get("expected"),
                    "actual_type": detail.get("actual_type"),
                    "value": detail.get("value"),
                    "stage": "baseline", "source_version": 0,
                    "error_detail": detail,
                    "mode": "regenerate",
                    "raw_output": getattr(error, "raw_output", None),
                    "retry": {"what": "initial_draft", "why": error.message,
                              "reused": ["idea", "constraints", "claims", "answers"]},
                })
                draft_error_message = f"{error.code}: {error.message}"
                continue
        if made_call:
            baseline_calls += 1
        if raw_baseline is None:
            baseline_attempts.append({
                "attempt": attempt, "status": "empty", "code": "EMPTY_OUTPUT",
                "message": "模型未返回需求初稿", "path": "baseline",
                "mode": "regenerate", "raw_output": None,
            })
            draft_error_message = "模型未返回需求初稿"
            continue
        # 字段修复只允许改动原错误字段及明确关联容器；其余内容被改写则拒绝应用。
        if (attempt > 1 and last_error.get("mode") == "repair"
                and isinstance(raw_baseline, dict)
                and isinstance(last_error.get("raw_output"), dict)):
            scope, changed = _repair_changed_paths(
                last_error.get("raw_output"), raw_baseline,
                last_error.get("error_detail") or {}, idea=idea,
                constraints=list(board.constraints))
            if scope:
                outside = [path for path in changed if not _path_within_scope(path, scope)]
                if outside:
                    scope_detail = {
                        "code": "REPAIR_SCOPE_VIOLATION",
                        "message": "字段修复改写了错误字段之外的无关内容："
                                   + "、".join(outside[:4]),
                        "field_path": outside[0],
                        "expected": f"仅允许修改 {scope} 及明确关联字段",
                        "actual_type": type(raw_baseline).__name__,
                        "value": raw_baseline,
                        "stage": "baseline", "source_version": 0,
                        "repair_scope": scope, "changed_paths": changed,
                    }
                    say(f"  · 该次输出无效，正在修复字段：只允许修改 {scope}，"
                        f"检测到无关改写 {outside[0]}")
                    baseline_attempts.append({
                        "attempt": attempt, "status": "scope_rejected",
                        "code": "REPAIR_SCOPE_VIOLATION",
                        "message": scope_detail["message"],
                        "path": outside[0],
                        "field_path": outside[0],
                        "expected": scope_detail["expected"],
                        "actual_type": scope_detail["actual_type"],
                        "value": scope_detail["value"],
                        "stage": "baseline", "source_version": 0,
                        "error_detail": scope_detail,
                        "mode": "regenerate",
                        "raw_output": raw_baseline,
                        "retry": {"what": "initial_draft_regenerate",
                                  "why": scope_detail["message"],
                                  "reused": ["idea", "constraints", "claims", "answers"]},
                    })
                    draft_error_message = f"REPAIR_SCOPE_VIOLATION: {scope_detail['message']}"
                    continue
        try:
            candidate = normalize_baseline_output(
                raw_baseline, idea=idea, constraints=board.constraints)
            problems = validate_initial_draft(candidate)
            if problems:
                raise ContractError("INITIAL_DRAFT_INVALID", "；".join(problems), "baseline",
                                    expected="complete requirements, references and delivery contract",
                                    actual_type=type(raw_baseline).__name__, value=raw_baseline)
        except ContractError as error:
            detail = error_payload(error, stage="baseline", source_version=0)
            if pre_error_detail and pre_error_detail.get("code"):
                detail.setdefault("underlying_code", pre_error_detail.get("code"))
            mode = "repair" if error.code in {
                "INVALID_FIELD", "INVALID_ENUM", "INVALID_BASELINE",
                "MISSING_FIELD", "MISSING_DELIVERY_CONTRACT",
                "MISSING_DELIVERY_FIELD", "DELIVERY_CONFLICT",
                "INVALID_OUTPUT", "INITIAL_DRAFT_INVALID"} else "regenerate"
            if attempt == 3 and last_error.get("mode") == "repair":
                # 多轮字段修复仍失败后才允许有限完整重生成。
                mode = "regenerate"
            if mode == "regenerate":
                say(f"  · 需求初稿该次输出无效且局部恢复失败，正在有限重新生成："
                    f"{detail.get('field_path') or '结构'}（{error.code}）")
            else:
                say(f"  · 需求初稿该次输出无效，正在修复字段："
                    f"{detail.get('field_path') or '结构'}（{error.code}）")
            baseline_attempts.append({
                "attempt": attempt, "status": "invalid", "code": error.code,
                "message": error.message, "path": getattr(error, "path", ""),
                "field_path": detail.get("field_path"),
                "expected": detail.get("expected"),
                "actual_type": detail.get("actual_type"),
                "value": detail.get("value"),
                "stage": "baseline", "source_version": 0,
                "error_detail": detail,
                "raw_text_output": raw_text_output,
                "mode": mode, "raw_output": raw_baseline,
                "retry": {"what": "initial_draft_format" if mode == "repair" else "initial_draft",
                          "why": error.message,
                          "reused": ["idea", "constraints", "claims", "answers"]},
            })
            draft_error_message = f"{error.code}: {error.message}"
            continue
        baseline = candidate
        baseline_attempts.append({"attempt": attempt, "status": "valid",
                                  "repaired_from_previous": attempt > 1})
        remember("baseline", SYNTHESIZER.id, baseline_context, raw_baseline)
        break

    (target / "initial_draft_attempts.json").write_text(
        json.dumps({"attempts": baseline_attempts}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")
    initial_draft_invalid = baseline is None
    if baseline is None:
        baseline = Baseline(
            idea=idea.strip(), constraints=list(board.constraints),
            product=_normalize_product({}, idea), requirements=[])
        baseline.status = "stopped"
        baseline.budget["failure_reason"] = "initial_draft_invalid"
        baseline.budget["initial_draft_attempts"] = baseline_attempts
    emit_progress({"type": "role_done", "phase": "discussion", "substage": "critique",
                   "role": SYNTHESIZER.id, "round": 0})
    for row in board.assumptions:
        text = row.get("text")
        if text and not any(a.get("text") == text for a in baseline.assumptions):
            baseline.assumptions.append({
                "id": f"ASM-{len(baseline.assumptions) + 1:03d}", "text": text,
                "verify_by": row.get("verify_by", ""), "status": "unverified",
                "source": "discussion",
            })
    for qid, row in replay_answers.items():
        answer = str(row.get("answer") or "").strip()
        if answer and not any(d.get("choice") == answer and "补充" in d.get("reason", "")
                              for d in baseline.decisions):
            baseline.add_decision(scope=f"用户补充 {qid}", choice=answer,
                                  reason="用户主动补充的约束，在轮次边界更新当前需求稿",
                                  policy="hard_constraint")
    for objection_id, decision_text in (resolutions or {}).items():
        baseline.add_decision(scope=f"用户裁决 {objection_id}",
                              choice=str(decision_text), reason="用户主动补充的裁决",
                              policy="hard_constraint",
                              issue_id=objection_id if objection_id.startswith("ISS-") else "")
    baseline.role_docs = role_doc_versions(list(REQUIRED_REVIEW_ROLES) + ["synthesizer"])
    # 显式配置的总周期上限；不再用 max(5, max_rounds+3) 或按版本数隐式抬高轮数。
    baseline.budget["configured_max_rounds"] = int(max_rounds)
    baseline.budget["limit"] = max(1, int(os.getenv("IDEAFLOW_DISCUSSION_MAX_CYCLES", "6") or 6))
    baseline.budget["round_limit_source"] = (
        "ENV IDEAFLOW_DISCUSSION_MAX_CYCLES" if os.getenv("IDEAFLOW_DISCUSSION_MAX_CYCLES")
        else "default 6")
    baseline.budget.setdefault("review_rounds", 0)
    baseline.budget.setdefault("revision_calls", 0)
    baseline.budget.setdefault("verification_calls", 0)
    baseline.budget.setdefault("total_calls", 0)
    baseline.budget["draft_attempts"] = baseline_calls
    baseline.budget["max_seconds"] = float(
        baseline.budget.get("max_seconds") or
        os.getenv("IDEAFLOW_DISCUSSION_MAX_SECONDS", "3600") or 3600)
    baseline.budget["max_total_calls"] = int(
        baseline.budget.get("max_total_calls") or
        os.getenv("IDEAFLOW_DISCUSSION_MAX_CALLS", "120") or 120)
    baseline.begin_attempt(now=time.time(), reason="start")
    baseline_ref[0] = baseline
    sync_call_stats(baseline.budget)

    def bump_calls(count: int = 1) -> None:
        sync_call_stats(baseline.budget)

    def budget_out() -> bool:
        if baseline.budget.get("exhausted"):
            return True
        if baseline.budget_exceeded():
            baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
            return True
        return False

    board.baseline = baseline.to_json()

    def checkpoint_baseline() -> None:
        sync_call_stats(baseline.budget)
        baseline.budget["persisted_active_seconds"] = round(
            baseline.budget_active_seconds(), 3)
        board.baseline = baseline.to_json()
        save_checkpoint(target, board, events, idea=idea, constraints=board.constraints,
                        answers=answers, options=board.options, max_rounds=max_rounds,
                        threshold=threshold, created_at=created_at, agent_name=agent.name,
                        warnings=warnings, resolutions=resolutions, cache_path=cache_file)

    checkpoint_baseline()
    events.emit("synthesizer", "baseline_drafted",
                f"需求基线 v{baseline.version}：{len(baseline.requirements)} 条需求",
                object_type="baseline", object_id=baseline.baseline_id, version=board.version)
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "baseline", "round": 0})

    view = _claims_view(board)
    max_cycles = 0 if initial_draft_invalid else int(baseline.budget["limit"])
    cycle = 0
    needs_full_review = True
    applied: dict[str, Any] = {"applied": [], "rejected": [], "pending": []}

    def link_new_issues(rows: list[dict[str, Any]]) -> None:
        for issue_row in rows:
            link_issue_objection(issue_row)

    def review_candidates(cycle_no: int) -> None:
        baseline.sync_constraint_candidates()
        baseline.sync_behavior_candidates()
        targeted_roles = [role_card("ba"), role_card("tech")]
        for attempt in range(2):
            pending = (baseline.pending_constraint_candidates()
                       + baseline.pending_behavior_candidates())
            if not pending:
                break
            entries = []
            for role_obj in targeted_roles:
                payload = {
                    "idea": idea, "constraints": baseline.constraints,
                    "baseline_version": baseline.version,
                    "baseline_hash": baseline.hash,
                    "review_task": "constraint_candidates",
                    "round": cycle_no,
                    "constraint_candidates": [{
                        "id": row.get("id"), "kind": row.get("kind", "constraint"),
                        "constraint": row.get("constraint"),
                        "target_ref": row.get("target_ref"),
                        "candidate_text": row.get("candidate_text"),
                        "left_ref": row.get("left_ref"),
                        "left_text": row.get("left_text"),
                        "right_ref": row.get("right_ref"),
                        "right_text": row.get("right_text"),
                        "question": row.get("question", ""),
                        "evidence": row.get("evidence"),
                        "assessment": row.get("assessment"),
                        "suggested_target": row.get("suggested_target"),
                        "previous_reviews": row.get("reviews") or [],
                    } for row in pending],
                }
                if attempt == 1:
                    payload["repair_error"] = (
                        "上一轮复核仍无法确定或缺少有效结论；请逐条给出更具体的原文证据并补齐字段，"
                        "仍不能确定时约束候选写 uncertain、行为候选写 insufficient。")
                entries.append((role_obj, payload))
            raws = respond_all("critique", entries,
                               kind="review_candidate" if attempt == 0 else "format")
            bump_calls(1)
            baseline.budget["constraint_review_calls"] = int(
                baseline.budget.get("constraint_review_calls") or 0) + len(entries)
            for role_obj, payload, raw in zip(targeted_roles, [item[1] for item in entries], raws):
                if raw is None:
                    continue
                try:
                    normalized_checks = normalize_constraint_review_output(
                        raw, role_id=role_obj.id, context=payload)["checks"]
                except ContractError as error:
                    warn("critique", role_obj, error)
                    continue
                baseline.apply_constraint_reviews(role_obj.id, normalized_checks)
            for issue in baseline.issues:
                if issue.get("candidate_id") and issue.get("status") == "open":
                    link_issue_objection(issue)
            baseline.sync_constraint_candidates()
            baseline.sync_behavior_candidates()
            if not (baseline.pending_constraint_candidates()
                    + baseline.pending_behavior_candidates()):
                break
            if budget_out():
                break

    def run_diagnosis(cycle_no: int) -> bool:
        targets = [row for row in baseline.issues
                   if row.get("status") == "open"
                   and int(row.get("fix_attempts") or 0) >= 2
                   and not row.get("diagnosis")]
        for issue in targets:
            role_id = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
            role_obj = role_card(role_id)
            context = deepcopy({
                "idea": idea, "constraints": baseline.constraints,
                "baseline_version": baseline.version,
                "baseline_hash": baseline.hash,
                "review_task": "root_cause_diagnosis",
                "round": cycle_no,
                "issue": issue,
                "issue_ids": [issue["id"]],
                "diagnosis_issues": [row for row in baseline.issues
                                     if row.get("id") == issue["id"]],
                "requirement_draft": baseline.to_agent_json(),
                "failure_history": list(issue.get("failed_fixes") or []),
                "existing_issues": [{"id": row["id"], "requirement_id": row["requirement_id"],
                                     "field": row.get("field"), "text": row.get("text"),
                                     "status": row.get("status")}
                                    for row in baseline.issues],
            })
            raw = None
            last_error = ""
            normalized = None
            for attempt in range(2):
                attempt_context = deepcopy(context)
                if attempt:
                    attempt_context["repair_error"] = f"上次根因诊断输出不合格：{last_error}"
                try:
                    raw = agent_call("critique", role_obj, attempt_context,
                                     kind="diagnosis" if attempt == 0 else "format")
                    normalized = normalize_diagnosis_output(
                        raw, role_id=role_obj.id, context=attempt_context)
                    break
                except ContractError as error:
                    last_error = error.message
                    warn("critique", role_obj, error)
                    normalized = None
            if normalized is None:
                baseline.budget["internal_error"] = {
                    "stage": "root_cause_diagnosis", "issue_id": issue["id"],
                    "message": last_error or "诊断未返回有效结果",
                }
                baseline.stop_reason = "internal_error"
                return True
            baseline.record_diagnosis(issue["id"], normalized, role_id=role_obj.id)
            if baseline.stop_reason in {"internal_error", "external_blocked",
                                        "verification_failed"}:
                return True
        return False

    def review_current(cycle_no: int) -> None:
        board.stage = "critique"
        events.stage = "critique"
        board.round = cycle_no
        emit_progress({"type": "substage_start", "phase": "discussion",
                       "substage": "critique", "round": cycle_no})
        say(f"第 {cycle_no} 轮审查当前需求稿 v{baseline.version}：确定性检查 + 6 角色找缺陷")
        link_new_issues(baseline.ensure_structural_issues(round_no=cycle_no, role_id="system"))
        review_candidates(cycle_no)
        review_context = deepcopy({
            "idea": idea, "constraints": baseline.constraints,
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
            "requirement_draft": baseline.to_agent_json(),
            "requirement_ids": [row["id"] for row in baseline.requirements],
            "existing_issues": [
                {"id": row["id"], "requirement_id": row["requirement_id"],
                 "field": row.get("field"), "text": row.get("text"),
                 "status": row.get("status")} for row in baseline.issues
            ],
            "claims": view,
        })
        raws = respond_all("critique", [(role, deepcopy(review_context))
                                        for role in DISCUSSION_ROLES])
        for index, role in enumerate(DISCUSSION_ROLES):
            raw = raws[index]
            if raw is None:
                # 某个角色调用失败时只补该角色一次，不重新发动全角色审查。
                try:
                    repair_context = deepcopy(review_context)
                    repair_context["repair_error"] = "上次审查调用失败，请只返回符合契约的 JSON"
                    raw = agent_call("critique", role, repair_context, kind="format")
                    if raw is not None:
                        raws[index] = raw
                        remember("critique", role.id, review_context, raw)
                except ContractError as error:
                    warn("critique", role, error)
                    continue
                if raw is None:
                    continue
            try:
                normalized_review = normalize_review_output(
                    raw, role_id=role.id, context=review_context)
            except ContractError as error:
                warn("critique", role, error)
                try:
                    repair_context = deepcopy(review_context)
                    repair_context["previous_raw_output"] = getattr(error, "raw_output", raw)
                    repair_context["validation_error"] = error_payload(
                        error, stage="critique", source_version=baseline.version)
                    repair_context["repair_error"] = (
                        f"上次审查输出格式不合格：{error.message}"
                        + (f"（field={error.path} expected={error.expected}）" if error.path else ""))
                    retry_raw = agent_call("critique", role, repair_context, kind="format")
                    if retry_raw is None:
                        continue
                    normalized_review = normalize_review_output(
                        retry_raw, role_id=role.id, context=review_context)
                    remember("critique", role.id, review_context, retry_raw)
                except ContractError as retry_error:
                    warn("critique", role, retry_error)
                    continue
            else:
                remember("critique", role.id, review_context, raw)
            link_new_issues(baseline.add_reviews(role.id, normalized_review["issues"],
                                                 round_no=cycle_no))
        bump_calls(1)
        baseline.budget["review_rounds"] = int(baseline.budget.get("review_rounds") or 0) + 1
        board.baseline = baseline.to_json()
        checkpoint_baseline()
        emit_progress({"type": "substage_end", "phase": "discussion",
                       "substage": "critique", "round": cycle_no})

    repair_steps = 0
    max_repairs = max(2, max_cycles * 2)
    for cycle in range(1, max_cycles + 1):
        if budget_out():
            break
        drained = baseline.drain_issue_backlog(limit=2)
        if drained:
            link_new_issues(drained)
            say(f"从候选队列分批转入 {len(drained)} 项问题")
        if needs_full_review:
            review_current(cycle)
            needs_full_review = False
        else:
            board.stage = "respond"
            events.stage = "respond"
            board.round = cycle
            say(f"第 {cycle} 轮针对未解决或失败复核的问题做局部修复，不重复六角色发散")
            review_candidates(cycle)

        gate_now = baseline.evaluate_gate()
        if gate_now["passed"]:
            break
        gate_classes = set((gate_now.get("failure_classes") or {}).values())
        open_issues = baseline.open_issues()
        if not open_issues:
            action = baseline.next_discussion_action(
                cycle=cycle, max_cycles=max_cycles, repair_steps=repair_steps,
                max_repairs=max_repairs, gate=gate_now)
            if action == "gate_repair":
                added = baseline.ensure_structural_issues(round_no=cycle, role_id="system")
                link_new_issues(added)
                added = added + baseline.ensure_gate_repair_issues(gate_now, round_no=cycle)
                link_new_issues(added)
                open_issues = baseline.open_issues()
                if not open_issues:
                    baseline.budget["internal_error"] = {
                        "stage": "gate", "reason": "门禁失败但没有可修复字段问题"}
                    baseline.stop_reason = baseline.stop_reason or "internal_error"
                    break
            elif action == "candidate_review":
                if cycle < max_cycles:
                    needs_full_review = False
                    continue
                baseline.budget["limit_reached"] = True
                baseline.stop_reason = baseline.stop_reason or "round_limit"
                break
            elif action == "stop_candidate":
                baseline.budget["candidate_uncertain"] = [
                    c.get("id") for c in baseline.constraint_review_candidates
                    if c.get("status") in {"open", "uncertain"}]
                baseline.stop_reason = baseline.stop_reason or "verification_failed"
                break
            elif action == "review":
                needs_full_review = True
                continue
            elif action in {"stop_budget", "stop_round", "stop_internal",
                            "stop_external"}:
                if action == "stop_budget":
                    baseline.budget["exhausted"] = True
                    baseline.stop_reason = baseline.stop_reason or "budget_exhausted"
                elif action == "stop_round":
                    baseline.budget["limit_reached"] = True
                    baseline.stop_reason = baseline.stop_reason or "round_limit"
                elif action == "stop_internal":
                    baseline.budget["internal_error"] = {
                        "stage": "gate", "checks": [
                            row for row in gate_now.get("failures") or []
                            if row.get("class") == "internal_error"]}
                    baseline.stop_reason = baseline.stop_reason or "internal_error"
                else:
                    baseline.stop_reason = baseline.stop_reason or "external_blocked"
                break
            elif not open_issues:
                needs_full_review = True
                continue
        if gate_now.get("stop") and all(row.get("status") == "blocked"
                                        for row in baseline.issues
                                        if row.get("status") in {"open", "pending_verification", "blocked"}):
            break
        if budget_out():
            break
        repair_steps += 1

        board.stage = "respond"
        events.stage = "respond"
        emit_progress({"type": "substage_start", "phase": "discussion",
                       "substage": "respond", "round": cycle})
        say(f"第 {cycle} 轮协调者自动裁决并修订 {len(open_issues)} 项问题")
        before_progress = baseline.progress_signature()
        baseline.ensure_issue_targets()
        agent_draft = baseline.to_agent_json()
        agent_open = [row for row in agent_draft["issues"]
                      if row.get("status") in {"open", "pending_verification"}]
        issue_targets: dict[str, dict[str, Any]] = {}
        for issue_row in open_issues:
            target_path = baseline.issue_target_path(issue_row)
            issue_targets[str(issue_row.get("id"))] = {
                "target_path": target_path,
                "target_value": baseline.issue_target_value(issue_row),
                "counterexample": issue_row.get("counterexample", ""),
                "fix_attempts": int(issue_row.get("fix_attempts") or 0),
            }
        for agent_row in agent_open:
            extra = issue_targets.get(str(agent_row.get("id")))
            if extra:
                agent_row.update(extra)
        coord_context = deepcopy({
            "baseline_version": baseline.version,
            "baseline_hash": baseline.hash,
            "requirement_draft": agent_draft,
            "issues": agent_open,
            "issue_targets": issue_targets,
            "constraints": baseline.constraints,
            "policy": POLICY_TEXT,
            "round": cycle,
            "requirement_ids": [row["id"] for row in baseline.requirements],
            "issue_ids": [row["id"] for row in open_issues],
        })
        emit_progress({"type": "role_start", "phase": "discussion", "substage": "respond",
                       "role": SYNTHESIZER.id, "round": cycle})
        revisions: list[dict[str, Any]] = []
        revision_format_ok = False
        revision_error = ""
        revision_error_detail: dict[str, Any] = {}
        raw_revision = None
        for attempt in range(3):
            if attempt == 0:
                raw_revision = replay("revise_draft", SYNTHESIZER.id, coord_context)
                if raw_revision is None:
                    try:
                        raw_revision = agent_call("revise_draft", SYNTHESIZER,
                                                  coord_context, kind="business")
                    except ContractError as error:
                        revision_error = error.message
                        revision_error_detail = error_payload(
                            error, stage="revise_draft", source_version=baseline.version)
                        warn("revise_draft", SYNTHESIZER, error)
                        raw_revision = None
            else:
                try:
                    repair_context = deepcopy(coord_context)
                    if raw_revision is not None:
                        repair_context["previous_raw_output"] = raw_revision
                    if revision_error_detail:
                        repair_context["validation_error"] = revision_error_detail
                    repair_context["repair_error"] = (
                        f"上次修订输出格式不合格：{revision_error}"
                        + (f"（field={revision_error_detail.get('field_path')}）"
                           if revision_error_detail.get("field_path") else ""))
                    raw_revision = agent_call("revise_draft", SYNTHESIZER,
                                              repair_context, kind="format")
                except ContractError as error:
                    revision_error = error.message
                    revision_error_detail = error_payload(
                        error, stage="revise_draft", source_version=baseline.version)
                    warn("revise_draft", SYNTHESIZER, error)
                    raw_revision = None
            baseline.budget["revision_calls"] = int(baseline.budget.get("revision_calls") or 0) + 1
            bump_calls(1)
            if raw_revision is None:
                revision_error = revision_error or "未返回结果"
                continue
            try:
                revisions = normalize_revision_output(raw_revision, context=coord_context)["revisions"]
                revision_format_ok = True
                remember("revise_draft", SYNTHESIZER.id, coord_context, raw_revision)
                break
            except ContractError as error:
                revision_error = error.message
                revision_error_detail = error_payload(
                    error, stage="revise_draft", source_version=baseline.version)
                warn("revise_draft", SYNTHESIZER, error)
        emit_progress({"type": "role_done", "phase": "discussion", "substage": "respond",
                       "role": SYNTHESIZER.id, "round": cycle})
        if not revision_format_ok:
            # 格式失败只做局部重试；仍失败时保留原版本并停止，不重新发动一轮全角色审查。
            say("协调者修订输出仍不合格，保留当前基线版本并停止推进")
            baseline.budget["format_failure"] = revision_error_detail or {
                "message": revision_error}
            board.baseline = baseline.to_json()
            checkpoint_baseline()
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "respond", "round": cycle})
            baseline.budget["stalled"] = True
            baseline.stop_reason = baseline.stop_reason or "patch_rejected"
            break
        version_before_cycle = baseline.version
        applied = baseline.apply_revisions(revisions, round_no=cycle)
        if applied["rejected"]:
            baseline.budget.setdefault("revision_rejections", []).append({
                "round": cycle, "attempt": 1, "rejected": deepcopy(applied["rejected"]),
            })
            baseline.budget.setdefault("retry_log", []).append({
                "what": "patch", "why": [row.get("reason") for row in applied["rejected"]],
                "reused": ["review_results", "baseline_requirements",
                           "unrejected_decisions"],
            })
        # applied=0 且存在 rejected 时，把具体拒绝原因交回协调者做有限局部重试；
        # 不重新发散、不重复六角色审查，也不因单个枚举/字段错误结束整轮。
        for local_attempt in range(2, 4):
            if applied["applied"] or not applied["rejected"] or budget_out():
                break
            feedback = [{
                "issue_id": row.get("issue_id"), "code": row.get("code"),
                "field": row.get("field"), "path": row.get("path"),
                "reason": row.get("reason"), "allowed": row.get("allowed"),
                "baseline_version": row.get("baseline_version"),
                "current_version": baseline.version,
            } for row in applied["rejected"]]
            retry_context = deepcopy(coord_context)
            retry_context["rejection_feedback"] = feedback
            retry_context["repair_error"] = (
                "上次修订被业务校验拒绝（仍未应用）："
                + "；".join(f"{item['issue_id']} {item['reason']}" for item in feedback[:4])
                + "。请只修正被拒绝项的字段、动作或取值，保持其他有效内容；"
                  "不得改写硬约束、删除原有验收，也不要改动未涉及的需求。")
            emit_progress({"type": "role_start", "phase": "discussion", "substage": "respond",
                           "role": SYNTHESIZER.id, "round": cycle})
            raw_retry = None
            reject_format = ""
            try:
                raw_retry = agent_call("revise_draft", SYNTHESIZER, retry_context,
                                       kind="business")
            except ContractError as error:
                reject_format = error.message
                warn("revise_draft", SYNTHESIZER, error)
            baseline.budget["revision_calls"] = int(baseline.budget.get("revision_calls") or 0) + 1
            baseline.budget["local_recovery_calls"] = int(baseline.budget.get("local_recovery_calls") or 0) + 1
            bump_calls(1)
            if raw_retry is None:
                break
            try:
                retry_revisions = normalize_revision_output(raw_retry, context=retry_context)["revisions"]
                remember("revise_draft", SYNTHESIZER.id, retry_context, raw_retry)
            except ContractError as error:
                reject_format = error.message
                warn("revise_draft", SYNTHESIZER, error)
                break
            applied = baseline.apply_revisions(retry_revisions, round_no=cycle)
            baseline.budget.setdefault("revision_rejections", []).append({
                "round": cycle, "attempt": local_attempt,
                "applied": list(applied["applied"]),
                "rejected": deepcopy(applied["rejected"]),
                "reason": reject_format,
            })
            baseline.budget.setdefault("retry_log", []).append({
                "what": "patch", "why": [row.get("reason") for row in feedback],
                "reused": ["review_results", "baseline_requirements",
                           "unrejected_decisions"],
                "attempt": local_attempt,
            })
        for issue in baseline.issues:
            sync_issue_objection(issue)
        board.baseline = baseline.to_json()
        checkpoint_baseline()

        # 修订必须由提出者或独立审查者复核；按复核角色分组批量调用，同一批读取同一不可变版本。
        pending_issues = [row for row in baseline.issues
                          if row.get("status") == "pending_verification"]
        if pending_issues:
            verification_draft = baseline.to_agent_json()
            grouped_verify: dict[str, list[dict[str, Any]]] = {}
            for issue in pending_issues:
                verifier_id = issue.get("role") if issue.get("role") in ALL_ROLES else "ba"
                grouped_verify.setdefault(verifier_id, []).append(issue)
            entries = []
            entry_meta = []
            for verifier_id, issue_rows in grouped_verify.items():
                for batch_index in range(0, len(issue_rows), 4):
                    chunk = issue_rows[batch_index:batch_index + 4]
                    cases = []
                    for issue in chunk:
                        agent_issue = next((row for row in verification_draft["issues"]
                                            if row.get("id") == issue["id"]), None)
                        agent_revision = next((row for row in verification_draft["revisions"]
                                               if row.get("id") == issue.get("revision_id")), None)
                        cases.append({
                            "issue": agent_issue, "revision": agent_revision,
                            "requirement_before": (agent_revision or {}).get("before"),
                            "requirement_after": (agent_revision or {}).get("after"),
                        })
                    verify_context = deepcopy({
                        "idea": idea, "cases": cases,
                        "issue_ids": [row["id"] for row in chunk],
                        "requirement_draft": verification_draft,
                    })
                    entries.append((role_card(verifier_id), verify_context))
                    entry_meta.append((verifier_id, chunk))
            if entries:
                say(f"  · 复核：{len(pending_issues)} 项按角色合并为 {len(entries)} 批并发复核")
            raws = respond_all("verify_fix", entries, kind="verify")
            bump_calls(1)
            baseline.budget["verification_calls"] = int(
                baseline.budget.get("verification_calls") or 0) + len(entries)
            for (verifier, verify_context), (verifier_id, chunk), raw in zip(entries, entry_meta, raws):
                checks = None
                last_verify_error = ""
                last_verify_raw = None
                for attempt in range(2):
                    if raw is None:
                        last_verify_error = last_verify_error or "复核未返回结果"
                        raw = None
                    else:
                        try:
                            checks = normalize_verify_output(
                                raw, role_id=verifier.id, context=verify_context)["checks"]
                            break
                        except ContractError as error:
                            last_verify_error = error.message
                            last_verify_raw = getattr(error, "raw_output", raw)
                            warn("verify_fix", verifier, error)
                    if attempt == 0:
                        try:
                            repair_context = deepcopy(verify_context)
                            repair_context["previous_raw_output"] = last_verify_raw
                            repair_context["repair_error"] = f"上次复核输出不合格：{last_verify_error}"
                            raw = agent_call("verify_fix", verifier, repair_context,
                                             kind="format")
                            bump_calls(1)
                        except ContractError as error:
                            warn("verify_fix", verifier, error)
                            raw = None
                if checks is None:
                    baseline.apply_verifications(
                        [{"issue_id": issue["id"], "verified": False,
                          "note": last_verify_error or "复核未返回结果"} for issue in chunk],
                        role_id=verifier.id)
                    continue
                remember("verify_fix", verifier.id, verify_context, raw)
                baseline.apply_verifications(checks, role_id=verifier.id)
                returned = {row.get("issue_id") for row in checks}
                missing = [issue["id"] for issue in chunk if issue["id"] not in returned]
                if missing:
                    baseline.apply_verifications(
                        [{"issue_id": issue_id, "verified": False,
                          "note": "复核未返回该项结果"} for issue_id in missing],
                        role_id=verifier.id)
                say(f"  · 复核：{verifier.name} 批次 {len(chunk)} 项完成")
            for issue in baseline.issues:
                sync_issue_objection(issue)
            board.baseline = baseline.to_json()
            checkpoint_baseline()

        after_progress = baseline.progress_signature()
        effective_progress = after_progress != before_progress
        baseline.budget.setdefault("progress_log", []).append({
            "round": cycle,
            "version_before": version_before_cycle,
            "version_after": baseline.version,
            "effective": effective_progress,
            "issues_resolved": sum(1 for row in baseline.issues
                                   if row.get("status") == "resolved"),
            "candidates_concluded": sum(1 for row in baseline.constraint_review_candidates
                                        if row.get("status") in {
                                            "consistent", "compatible", "conflict", "resolved"}),
        })
        baseline.budget["effective_progress"] = effective_progress
        if run_diagnosis(cycle):
            board.baseline = baseline.to_json()
            checkpoint_baseline()
            emit_progress({"type": "substage_end", "phase": "discussion",
                           "substage": "respond", "round": cycle})
            break
        board.baseline = baseline.to_json()
        events.emit("host", "baseline_revision_round",
                    f"第 {cycle} 轮：接受并修订 {len(applied['applied'])} 项，"
                    f"拒绝 {len(applied['rejected'])} 项",
                    object_type="baseline", object_id=baseline.baseline_id,
                    version=board.version)
        emit_progress({"type": "substage_end", "phase": "discussion",
                       "substage": "respond", "round": cycle})
        gate_after = baseline.evaluate_gate()
        if gate_after["passed"]:
            break
        if baseline.open_issues():
            needs_full_review = False
        else:
            needs_full_review = True
        if baseline.version == version_before_cycle:
            baseline.budget["stalled"] = True
            if not baseline.stop_reason:
                baseline.stop_reason = ("patch_rejected" if applied.get("rejected")
                                        else "no_progress")
            break
        if after_progress == before_progress and any(
                row.get("diagnosis") for row in baseline.issues if row.get("status") == "open"):
            baseline.budget["stalled"] = True
            if not baseline.stop_reason:
                baseline.stop_reason = "no_progress"
            break
        if cycle >= max_cycles:
            baseline.budget["limit_reached"] = True
            if not baseline.stop_reason:
                baseline.stop_reason = "round_limit"
            break

    emit_progress({"type": "substage_start", "phase": "discussion", "substage": "gate", "round": cycle})
    say("门禁检查：核对唯一范围、可判定验收、问题闭合与版本绑定")
    if initial_draft_invalid:
        baseline.stop_reason = "initial_draft_invalid"
        gate_result = {
            "passed": False, "stop": True,
            "reasons": [f"initial_draft_invalid: {draft_error_message or '需求初稿无效'}"],
            "checks": baseline.evaluate_gate().get("checks", []),
        }
    else:
        gate_result = baseline.evaluate_gate()
        if not gate_result["passed"] and not baseline.stop_reason:
            classes = set((gate_result.get("failure_classes") or {}).values())
            if "internal_error" in classes:
                baseline.stop_reason = "internal_error"
            elif "budget_exhausted" in classes:
                baseline.budget["exhausted"] = True
                baseline.stop_reason = "budget_exhausted"
            elif "external_blocked" in classes:
                baseline.stop_reason = "external_blocked"
            elif "candidate_pending" in classes or "repair_required" in classes:
                baseline.stop_reason = "verification_failed"
            elif "review_pending" in classes:
                baseline.stop_reason = "round_limit"
            else:
                baseline.stop_reason = "no_progress"
    if gate_result["passed"]:
        baseline.publish(by="agent_consensus")
        baseline.gate = baseline.evaluate_gate()
        board.baseline = baseline.to_json()
        events.emit("host", "baseline_published",
                    f"需求基线 {baseline.baseline_id} v{baseline.version} 通过质量门禁并自动发布",
                    object_type="baseline", object_id=baseline.baseline_id, version=board.version)
        say(f"需求基线发布：{baseline.baseline_id} v{baseline.version}")
    else:
        baseline.status = "stopped"
        if not baseline.stop_reason:
            warning_codes = {str(row.get("code") or "") for row in warnings}
            if warning_codes & {"CLI_AUTH_REQUIRED", "CLI_NOT_CONFIGURED", "CLI_TIMEOUT",
                                "CLI_BAD_OUTPUT", "CLI_TURN_FAILED", "MODEL_AUTH_FAILED",
                                "MODEL_QUOTA", "PROVIDER_UNAVAILABLE"}:
                baseline.stop_reason = "provider_error"
            elif warning_codes & {"CLI_START_FAILED"}:
                baseline.stop_reason = "environment_blocked"
            elif baseline.budget.get("exhausted"):
                baseline.stop_reason = "budget_exhausted"
            elif any(row.get("last_verification") and row.get("status") == "open"
                     for row in baseline.issues):
                baseline.stop_reason = "verification_failed"
            elif gate_result.get("stop"):
                baseline.stop_reason = "verification_failed"
            else:
                baseline.stop_reason = "no_progress"
        baseline.gate = gate_result
        board.baseline = baseline.to_json()
        events.emit("host", "requirement_gate_stopped",
                    "需求基线停止：" + "；".join(gate_result["reasons"][:3]),
                    object_type="baseline", object_id=baseline.baseline_id, version=board.version)
        say("需求基线未通过门禁，已保存并停止：" + "；".join(gate_result["reasons"][:2]))
    sync_call_stats(baseline.budget)
    baseline.budget["persisted_active_seconds"] = round(
        baseline.budget_active_seconds(), 3)
    board.baseline = baseline.to_json()
    baseline_json = json.dumps(baseline.to_json(), ensure_ascii=False, indent=2)
    (target / "baseline.json").write_text(baseline_json, encoding="utf-8")
    (target / f"baseline.v{baseline.version}.json").write_text(baseline_json, encoding="utf-8")
    emit_progress({"type": "substage_end", "phase": "discussion", "substage": "gate", "round": cycle})
    if baseline.status == "published":
        record_discussion("baseline_published",
                          f"需求基线 {baseline.baseline_id} v{baseline.version} 通过门禁并自动发布")
        _ = apply_confirmed_discussion_answers()
    else:
        record_discussion("requirement_gate_stopped",
                          "需求基线停止：" + "；".join(gate_result.get("reasons", [])[:3]))

    if baseline.status == "published":
        # 基线发布后范围已冻结：不再生成新的候选方案、立场签署或伪共识取舍。
        board.stage = "proposal"
        events.stage = "proposal"
        board.narrative = {
            "background": f"用户提出「{idea[:60]}」。需求基线 {baseline.baseline_id} "
                          f"v{baseline.version} 已通过质量门禁并自动发布，后续以基线为唯一事实来源。",
            "users": "、".join(baseline.product.get("target_users") or []) or "见需求基线",
            "value": "本版范围已冻结；基线发布后不再生成候选方案或重新开启产品取舍。",
            "tech": "技术约束、外部依赖与验收边界以需求基线及后续规格为准。",
            "ops": "", "metrics": "；".join(
                f"{row['id']} {row.get('name', '')}" for row in baseline.requirements[:5]),
        }
        board.options = []
        board.stances = {}
        board.work_packages = []
        board.not_adopted = []
        board.non_goals = [
            {"item": row.get("item", ""), "reason": row.get("reason", "")}
            for row in (baseline.product.get("non_goals") or []) if row.get("item")
        ]
        board.set_pseudo_check({
            "triggered": False, "raised": [],
            "note": "需求基线发布后不再进行新一轮立场签署或伪共识复核",
        })
        say("需求基线已冻结：跳过旧的候选方案生成与六角色签署")

    # ---------- 收敛与 Proposal ----------
    if baseline.status != "published":
        board.narrative = board.narrative or {
            "background": f"用户提出「{idea[:40]}」。需求基线未通过质量门禁，未进入下一阶段。",
            "users": "见未发布的需求基线草稿",
            "value": "", "tech": "", "ops": "", "metrics": "",
        }
        board.options = board.options or []
        board.work_packages = board.work_packages or []
    board.divergence = divergence_map(board)
    published = baseline.status == "published"
    reason_text = ("需求基线通过发布门禁，自动发布" if published
                   else "；".join(gate_result.get("reasons", [])[:3]) or "需求基线未通过门禁")
    board.set_consensus("consensus" if published else "no_consensus", reason_text)
    try:
        support_value = max((row["ratio"] for row in option_support(board)), default=0.0)
    except Exception:
        support_value = 0.0
    board.set_termination({
        "reason": ("initial_draft_invalid" if initial_draft_invalid
                   else "consensus" if published else "gate_stopped"),
        "label": reason_text,
        "support": support_value,
        "round": cycle,
        "blocking": len(baseline.open_issues()),
        "baseline": gate_result,
    })
    board.stage = "proposal"
    events.emit("host", "consensus_decided",
                f"共识状态：{board.consensus_state()}（{reason_text}）",
                object_type="run", object_id=run_id, version=board.version)
    record_discussion("discussion_completed", "需求基线与讨论已归档")
    save_checkpoint(target, board, events, idea=idea, constraints=board.constraints,
                    answers=answers, options=board.options, max_rounds=max_rounds,
                    threshold=threshold, created_at=created_at, agent_name=agent.name,
                    warnings=warnings, resolutions=resolutions, cache_path=cache_file)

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
                                   if not row.get("resolution")]),
            "rounds": cycle,
        },
        "termination": {"reason": board.termination["reason"],
                        "label": board.termination["label"],
                        "support": support_value},
        "support": option_support(board),
        "consensus": board.snapshot()["consensus"],
        "opinions": opinion_counts,
        "warnings": warnings,
        "direct_spec_handoff": False,
        "status": baseline.status,
        "stop_reason": baseline.stop_reason,
        "failure_reason": ("initial_draft_invalid" if initial_draft_invalid else ""),
        "gate": gate_result,
        "baseline": baseline.to_json(),
    }
    (target / "run.json").write_text(
        json.dumps({**report, "idea": idea, "constraints": board.constraints,
                    "created_at": created_at, "agent": agent.name},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    if on_checkpoint and not handoff_to_spec:
        if gate_result["passed"]:
            on_checkpoint("req_discussion_done", "讨论完成")
        elif confirm_inputs and await_answers and answer_gate:
            on_checkpoint("req_discussion_gate", "需求发布门禁未通过")
    return RunResult(run_id=run_id, out_dir=target, board=board, events=events,
                     proposal_path=proposal_path, report=report)
