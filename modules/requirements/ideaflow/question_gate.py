"""人工问题的统一出口：独立复核、全局语义归并、内部收敛与有限修订。"""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

from .human_gate import (
    INTERNAL, INTERNAL_REVIEW, OPTION_TEMPLATE, ROW_RETRIES, _commit_review, _fail_row,
    _discussion_context, _field_error, _opposite_conditions, _review_evidence, _review_rows,
    _settled, _validate_item, apply_gate_answers, gate_cover_from_answers,
    is_compound_question,
)
from .roles import role_card
from .triage import link_duplicate, merge_duplicates
from .blackboard import _question_key
from .call_progress import call_with_progress


AUDIT_BATCH_SIZE = 6
PUBLIC_GUIDANCE = ("why_human", "impact", "answer_hint", "recommendation")


def _signature(row):
    content = {key: row.get(key) for key in ("text", "options", "decision_key", *PUBLIC_GUIDANCE)}
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def reviewed_question(row):
    audit = row.get("question_audit") or {}
    return (audit.get("version") == 1 and audit.get("category") in {"user_fact", "business_tradeoff"}
            and audit.get("signature") == _signature(row))


def _text(value, field):
    if not isinstance(value, str) or not 4 <= len(value.strip()) <= 300:
        raise ValueError(f"{field} 须为具体说明，不能留空")
    return value.strip()


def _approve(result, row, vocabulary):
    category = result.get("category")
    if category not in {"user_fact", "business_tradeoff"}:
        raise ValueError("只有用户独有事实或实质业务取舍可进入人工列表")
    if INTERNAL_REVIEW.search(row.get("original", "") + row["text"]):
        raise ValueError("内部复核诊断必须回到讨论修订")
    visible_vocabulary = " ".join((vocabulary, str(row.get("original") or ""),
                                   str(row.get("text") or "")))
    text = _text(result.get("text"), "题干")
    if _field_error(text, visible_vocabulary) or is_compound_question(text) or len(re.findall(r"[？?]", text)) > 1:
        raise ValueError("题干必须完整、独立、一次只问一件事，且不含内部术语")
    if not re.search(r"[？?]$|请(?:填写|提供|说明|选择)", text):
        raise ValueError("题干须是可回答的完整问题，不能把陈述片段加到人工列表")
    if (not re.search(r"谁|哪|多久|多长|何时|多少|能否|是否|吗|什么|怎么|如何|怎样|还是|请(?:填写|提供|说明|选择)|"
                      r"\b(?:who|what|when|which|where|why|how|can|should|would|will|do|does|is|are)\b", text, re.I)
            or re.search(r"此条|此项|这条|这项|该条|该项|上述|关于「", text)):
        raise ValueError("题干缺少完整提问或依赖用户不可见的上下文")
    options = result.get("options")
    if not isinstance(options, list):
        raise ValueError("options 须为列表")
    if options and (not 2 <= len(options) <= 6 or len(set(options)) != len(options)):
        raise ValueError("选择题须有 2–6 个互不重复的选项")
    for number, option in enumerate(options, start=1):
        detail = _field_error(option, visible_vocabulary, option=True)
        if detail:
            raise ValueError(f"第 {number} 个选项须用用户能理解的说法。{detail}。"
                             "直接说明用户如何操作及其结果，保留原选项的取舍。")
    guidance = {}
    for field in PUBLIC_GUIDANCE[:3]:
        value = _text(result.get(field), field)
        if INTERNAL.search(value) or OPTION_TEMPLATE.search(value):
            raise ValueError(f"{field} 答题说明必须使用用户能理解的语言")
        guidance[field] = value
    recommendation = result.get("recommendation", "")
    if (not isinstance(recommendation, str)
            or INTERNAL.search(recommendation) or OPTION_TEMPLATE.search(recommendation)
            or len(recommendation) > 300):
        raise ValueError("建议须使用用户能理解的语言")
    if category == "business_tradeoff" and (not options or not recommendation):
        raise ValueError("业务取舍须给出可比较选项和讨论建议，不能把裸问题交给用户")
    identity = result.get("decision_key")
    if not isinstance(identity, dict):
        raise ValueError("须提供业务对象、适用条件及唯一决策维度以全局去重")
    if any(not isinstance(identity.get(key), str) or not 1 <= len(identity[key].strip()) <= 80
           for key in ("subject", "condition", "dimension")):
        raise ValueError("决策身份的对象、条件、维度须为 1–80 字的具体说明")
    identity = {key: identity[key].strip() for key in ("subject", "condition", "dimension")}
    if any(re.search(r"\b(?:Q|OBJ|CLM|DEC)-\d+\b", value) for value in identity.values()):
        raise ValueError("决策身份不能使用问题编号")
    return dict(text=text, options=[{"key": chr(65 + i), "text": value} for i, value in enumerate(options)],
                **guidance, recommendation=recommendation, decision_key=identity)


def _identity(row):
    identity = row.get("decision_key") or {}
    return tuple(_question_key(identity.get(key, "")) for key in ("subject", "condition", "dimension"))


def _duplicate(result, row, by_id, order):
    target = by_id.get(result.get("target_id"))
    if not target or target is row or target.get("duplicate_of") or target.get("gate_children"):
        raise ValueError("归并须指向已有主问题或已答问题")
    if not target.get("resolution") and order.get(target["id"], len(order)) >= order[row["id"]]:
        raise ValueError("待答项只能合并到更早的主问题，禁止循环归并")
    _text(result.get("reason"), "语义等价理由")
    left, right = row["text"], target["text"]
    if (_opposite_conditions(left, right)
            or re.findall(r"\d+(?:\.\d+)?", left) != re.findall(r"\d+(?:\.\d+)?", right)):
        raise ValueError("条件或数量不同的问题不能归并")
    return target


def audit_human_gate(board, agent, events, *, ledger=None, persist=None, respond=None,
                     on_validated=None, progress=None, reuse_approved=False, workers=None):
    """所有发布入口均须调用。复核失败关闭发布，绝不兜底成新的人工问题。

    与提出人工题的技术角色分开，需求角色独立判断必要性、可答性和语义重复。
    每批均携带完整问题清单和答案；重试只修订失败项，且不信任历史 human_ready。
    """
    if workers is None:
        workers = 3 if getattr(agent, "name", "") in {"cli", "llm"} else 1
    workers = max(1, min(workers, 3))
    merge_duplicates(board, events)
    by_id = {row["id"]: row for row in board.open_questions + board.objections}
    candidates = [row for row in by_id.values() if row.get("human_ready") and not (
        _settled(row) or row.get("gate_children"))]
    order = {row["id"]: index for index, row in enumerate(candidates)}
    # 只有从同一检查点恢复、且确认依据未改变时才复用完整的复核签名。
    if reuse_approved:
        candidates = [row for row in candidates if not reviewed_question(row)
                      or row.get("triage") == "technical_error"
                      or (ledger is not None and row["id"] in ledger.data["failures"])]
    for row in candidates:
        row.pop("question_audit", None)
    errors = {}

    def context_for(batch, repairs):
        evidence, scope = _review_evidence(board)
        parent_ids = {row.get("parent_id") for row in batch}
        item_fields = ("id", "text", "original", "options", "blocking", "parent_id", "decision_key")
        return {"items": [{key: deepcopy(row[key]) for key in item_fields if key in row} for row in batch],
                "source_issues": [{"id": row["id"], "text": row["text"],
                                   "candidate_ids": row.get("gate_children", [])}
                                  for row in by_id.values() if row["id"] in parent_ids],
                "all_questions": [{key: deepcopy(row[key]) for key in
                                   ("id", "text", "resolution", "decision_key", "duplicate_of", "gate_children")
                                   if row.get(key)}
                                  for row in by_id.values() if row.get("human_ready") or row.get("resolution")],
                "evidence": evidence, "evidence_scope": scope,
                **_discussion_context(board, batch, limit=24 if repairs else 12), "final_gate": True,
                "repair_errors": repairs}

    def request(context):
        try:
            return (respond or agent.respond)("question_audit", role_card("ba"), deepcopy(context)), None
        except Exception as error:
            return None, error

    def commit(group, context, raw, error):
        vocabulary = " ".join(context["evidence"].values())
        results = _review_rows(raw, {row["id"] for row in group})
        if error:
            for row in group:
                errors[row["id"]] = f"独立复核调用失败：{type(error).__name__}: {error}"
        for row in group:
            identifier = row["id"]
            result = results.get(identifier)
            if not result:
                errors.setdefault(identifier, "未返回该编号的有效 JSON 对象。只返回 items 数组及本次指定编号，避免解释或 Markdown。")
                continue
            try:
                action = result.get("action")
                if action == "approve":
                    fields = _approve(result, row, vocabulary)
                    canonical = next((other for other in by_id.values() if other is not row
                                      and (reviewed_question(other) or other.get("resolution"))
                                      and other.get("decision_key") and _identity(other) == _identity(fields)), None)
                    if canonical:
                        target = _duplicate({"target_id": canonical["id"], "reason": "同一业务对象和条件下的同一决策"},
                                            row, by_id, order)
                        link_duplicate(row, target, by_id, board, events)
                        if ledger is not None:
                            ledger.mark(identifier, "merged")
                    else:
                        row.update(fields, triage="needs_human")
                        row.pop("review_error", None)
                        row["question_audit"] = {"version": 1, "category": result["category"],
                                                 "signature": _signature(row), "reviewer": "ba"}
                        if ledger is not None:
                            ledger.clear_failure(identifier)
                            request = ledger.request(identifier)
                            if request:
                                request.update(text=row["text"], options=deepcopy(row["options"]))
                elif action == "duplicate":
                    target = _duplicate(result, row, by_id, order)
                    link_duplicate(row, target, by_id, board, events)
                    if ledger is not None:
                        ledger.mark(identifier, "merged")
                elif action == "resolve":
                    decision = result.get("decision")
                    if not isinstance(decision, dict) or decision.get("action") not in {"resolved", "converged", "engineering"}:
                        raise ValueError("内部收敛须返回有依据、理由和验证方式的具体决定")
                    _validate_item(decision, row, context)
                    _commit_review(board, row, decision, events, by_id, ledger)
                else:
                    raise ValueError("须先讨论解决、复用答案或归并；确需用户时才批准可答问题")
                errors.pop(identifier, None)
                events.emit("ba", "question_audited", f"{identifier} 独立复核：{action}",
                            object_type="question", object_id=identifier, version=board.version)
            except (ValueError, KeyError, TypeError) as error:
                errors[identifier] = str(error)
        if progress:
            progress(f"人工问题独立复核：本次处理完成，{sum(row['id'] in errors for row in group)} 项需修订")
        if on_validated and all(row["id"] not in errors for row in group):
            on_validated(context, raw)
        if ledger is not None:
            ledger.save()
        if persist:
            persist()

    for attempt in range(ROW_RETRIES + 1):
        active = [row for row in candidates if not _settled(row) and not reviewed_question(row)]
        if not active:
            break
        # 首次按批复核，失败项逐步缩小批次，最后单独修订。
        size = (AUDIT_BATCH_SIZE, 3, 1)[min(attempt, 2)]
        groups = [active[index:index + size] for index in range(0, len(active), size)]
        for start in range(0, len(groups), workers):
            wave = groups[start:start + workers]
            contexts = [context_for(group, {row["id"]: errors[row["id"]] for row in group
                                            if row["id"] in errors}) for group in wave]
            batch_range = str(start + 1) if len(wave) == 1 else f"{start + 1}–{start + len(wave)}"
            label = (f"人工问题独立复核：第 {batch_range}/{len(groups)} 批，"
                     f"第 {attempt + 1}/{ROW_RETRIES + 1} 次，共 {sum(map(len, wave))} 项")

            def request_wave():
                if len(contexts) == 1:
                    return [request(contexts[0])]
                with ThreadPoolExecutor(max_workers=len(contexts)) as pool:
                    return list(pool.map(request, contexts))

            responses = call_with_progress(request_wave, progress, label)
            # 模型只读快照，主线程按题目原顺序校验、去重、落盘。
            for group, context, (raw, error) in zip(wave, contexts, responses):
                commit(group, context, raw, error)

    for row in candidates:
        if row["id"] in errors and not _settled(row):
            _fail_row(ledger, row, events, "人工问题独立复核未通过：" + errors[row["id"]], persist)

    apply_gate_answers(board, {})
    gate_cover_from_answers(board, ledger)
    if ledger is not None:
        ledger.save()
    if persist:
        persist()
    return errors
