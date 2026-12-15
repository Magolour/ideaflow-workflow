"""整理待答条目，校验依据，逐项提交人工入口。"""
from __future__ import annotations

import re
import unicodedata
from copy import deepcopy

from .blackboard import _question_key, _question_topic
from .contracts import ContractError, normalize_question
from .gate_ledger import unmapped_clauses
from .roles import role_card
from .storage import now_iso
from .triage import is_blocking, link_duplicate, merge_duplicates


TECHNICAL = re.compile(r"(?<![A-Za-z0-9_])(?:argv|stdin|stdout|stderr|shell|CI|argparse|API|SDK)(?![A-Za-z0-9_])|"
                       r"操作数|运算符|一元|数据结构|退出码|命令行|表达式|数据库|线程|协议|\w+\.py\b", re.I)
INTERNAL = re.compile(r"\`|(?<!\w)--[a-z][\w-]*|\b[\w-]+\([^)]*\)", re.I)
USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|目标用户|使用者|客户|使用场景")
BATCH_SIZE = 12
ROW_RETRIES = 2
FINAL_REPAIR = ("最终门（final_gate=true）对 OBJ- 和 Q- 均禁止 discuss。"
                "resolved 须逐字引用同一依据中能完整回答原题的一句或多句原文，用；分隔。"
                "无法核验时改用 human，给出 1–3 道不含内部术语的业务确认题，fields 与 questions 一一对应。"
                "仅纯内部实现可用 engineering，须给出相关依据、具体取舍和理由。")
MULTIPLE_PARTS = re.compile(r"[，,；;？?].+|(?:以及|并且|同时|分别|并).+(?:什么|如何|是否|多少|哪|怎样)")
SCOPE_MARKERS = re.compile(r"不(?:得|允许|支持|应|能)|禁止|仅|除外|首版|上线后|提前|逾期|失败|成功|离线|在线")
SUBJECT_END = re.compile(r"是否|应该|应当|需要|如何|怎样|怎么|(?:应|要)?(?:保留|采用|使用|支持|选择)|[，,；;？?]")
IMPLEMENTATION = re.compile(r"内部实现|数据结构|索引实现|数据库索引|缓存实现|线程模型|模块拆分|代码组织")
EXTERNAL_BEHAVIOR = re.compile(
    r"业务|用户|输入|输出|格式|提示|退出码|功能范围|验收|时限|延迟|隐私|权限|安全|兼容|运行环境|保留时长"
)


def _internal_implementation(text):
    return bool(IMPLEMENTATION.search(text) and not EXTERNAL_BEHAVIOR.search(text))



def plain_question(text, vocabulary=""):
    if not isinstance(text, str) or not 2 <= len(text.strip()) <= 120:
        return False
    allowed = {match.group().casefold() for match in TECHNICAL.finditer(vocabulary)}
    return (not INTERNAL.search(text)
            and all(match.group().casefold() in allowed for match in TECHNICAL.finditer(text))
            and len(re.findall(r"[？?]", text)) <= 1
            and not re.search(r"[；;]|[，,].*(?:谁|是否|还是|另外|同时还|多少|什么|如何|为何|哪[个些])", text))


def plain_field_question(text, vocabulary=""):
    """字段题干只拦内部实现词；是否复合由字段拆解和补问处理。"""
    if not isinstance(text, str) or not 2 <= len(text.strip()) <= 160:
        return False
    allowed = {match.group().casefold() for match in TECHNICAL.finditer(vocabulary)}
    return (not INTERNAL.search(text)
            and all(match.group().casefold() in allowed for match in TECHNICAL.finditer(text)))


def _terms(text):
    value = re.sub(r"是否|什么|如何|怎么|请问|还是|应该|应当|需要|多少|哪里|什么样|明确|必须", " ", text.casefold())
    terms = set(re.findall(r"[a-z][a-z0-9_]+", value))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", value):
        terms.update(phrase[i:i + 2] for i in range(len(phrase) - 1))
    return terms


def _relevant(question, basis):
    fragments = re.split(r"[，,；;？?]", question)
    relevant = [_terms(fragment) for fragment in fragments if _terms(fragment)]
    terms = _terms(basis)
    shared = [part & terms for part in relevant]
    return bool(shared and all(shared) and len(set().union(*shared)) >= 2)


OPPOSITE_CONDITIONS = (
    ("成功", "失败"),
    ("提前", "逾期"),
    ("离线", "在线"),
    ("上线前", "上线后"),
)


def _merge_compatible(question, target):
    """校验模型提出的 merge 归并：允许长讨论原句归并到精炼主卡片，拦截对立条件与不同实体误合并。"""
    if _equivalent(question, target):
        return True
    left, right = _question_key(question), _question_key(target)
    for pos, neg in OPPOSITE_CONDITIONS:
        left_pos, left_neg = pos in left, neg in left
        right_pos, right_neg = pos in right, neg in right
        if (left_pos and not left_neg and right_neg and not right_pos) or (
                left_neg and not left_pos and right_pos and not right_neg):
            return False
    # 两个短单句且主语完全无交集时（如“归档记录”vs“备份记录”），禁止跨实体合并。
    if not MULTIPLE_PARTS.search(left) and not MULTIPLE_PARTS.search(right):
        left_subject, right_subject = (
            re.sub(r"[的\s]", "", SUBJECT_END.split(re.sub(r"^请问[,，]?\s*", "", text), 1)[0])
            for text in (left, right))
        if (left_subject and right_subject and left_subject != right_subject
                and left_subject not in right_subject and right_subject not in left_subject):
            return False
    left_terms, right_terms = _terms(left), _terms(right)
    shared = len(left_terms & right_terms)
    smaller = min(len(left_terms), len(right_terms))
    return shared >= 2 and (shared >= 3 or (smaller > 0 and shared / smaller >= 0.35))


def _equivalent(question, target):
    left, right = _question_key(question), _question_key(target)
    if left == right:
        return True
    topic = _question_topic(question)
    if topic and topic == _question_topic(target):
        return True
    if (MULTIPLE_PARTS.search(left) or MULTIPLE_PARTS.search(right)
            or re.findall(r"\d+(?:\.\d+)?", left) != re.findall(r"\d+(?:\.\d+)?", right)
            or set(SCOPE_MARKERS.findall(left)) != set(SCOPE_MARKERS.findall(right))):
        return False
    # 词汇重合只证明议题相近。对象必须一致，才能认可模型提出的等价关系。
    left_subject, right_subject = (
        re.sub(r"[的\s]", "", SUBJECT_END.split(re.sub(r"^请问[,，]?\s*", "", text), 1)[0])
        for text in (left, right))
    if not left_subject or left_subject != right_subject:
        return False
    left_terms, right_terms = _terms(left), _terms(right)
    shared = len(left_terms & right_terms)
    return shared >= 3 and 2 * shared >= max(len(left_terms), len(right_terms))


def _clauses(text):
    return [part.strip() for part in re.split(r"[。；;！!\n]", text) if part.strip()]


def _source_statements(text):
    return {_canonical_decision(re.sub(r"^(?:按(?:明确)?要求|必须)", "", line.strip()))
            for line in _clauses(text) if not re.search(r"[？?]", line)}

QUESTION_PART = re.compile(r"谁|哪些|是否|还是|怎样|如何|什么|多少|哪[个些种]|怎么|处理|显示|支持|采用|输出|返回|定义|保留|选择|纳入|限制")


def is_compound_question(text):
    """只有多个独立问句/决策维度才算复合题；单个逗号不能自动判复合。"""
    parts = [part.strip() for part in re.split(r"[，,；;]", str(text or "")) if part.strip()]
    if len(parts) < 2:
        return False
    return sum(1 for part in parts if QUESTION_PART.search(part)) >= 2


def _canonical_decision(text):
    """只做形式归一化；是否等价由类型化决策决定，不靠词义相似度。"""
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = re.sub(r"^(?:按(?:明确)?要求|必须|应当|应该)", "", value.strip())
    return re.sub(r"[\s，。；;、,.:：()（）\[\]【】!?？]+", "", value)


def _resolution(row, item, context):
    resolution = row.get("resolution")
    basis = row.get("basis_ids")
    evidence = context["evidence"]
    if (not isinstance(resolution, str) or not resolution.strip()
            or not isinstance(basis, list) or not basis
            or any(not isinstance(ref, str) or ref not in evidence for ref in basis)
            or re.search(r"按最小范围继续|采用最小实现|按假设继续|待确认|待定|可考虑|尚未明确", resolution)):
        raise ValueError("裁决须引用已确认依据")
    clauses = _clauses(resolution)
    statements = _source_statements(resolution)
    if not statements or "" in statements or re.search(r"[？?]", resolution):
        raise ValueError("裁决须使用已确认的陈述句")
    # 多句必须逐句来自同一依据，相关性只看摘录，不能借用未引用的上下文。
    if len(clauses) > 1:
        quotes = set(clauses)
        if (not _relevant(item["text"], resolution)
                or any(not quotes.issubset(_clauses(evidence[ref])) for ref in basis)):
            raise ValueError("裁决须使用能回答原问题的已确认原文")
    scope = context.get("evidence_scope", {})
    matched = [ref for ref in basis
               if statements <= _source_statements(evidence[ref])
               and (ref == "IDEA" or ref.startswith(("Q-", "OBJ-"))
                    or _relevant(item["text"], scope.get(ref, "") + " " + evidence[ref]))]
    if len(matched) != len(basis) or any(
            ref.startswith(("Q-", "OBJ-")) and not _equivalent(item["text"], scope[ref])
            for ref in basis if ref in scope):
        raise ValueError("裁决须使用能回答原问题的已确认原文")
    # 同一已确认主题出现另一条独立答案时保留阻断。避免引用旧口径覆盖人工裁决。
    for ref, heading in scope.items():
        if ref in evidence and _relevant(item["text"], heading):
            if not statements <= _source_statements(evidence[ref]):
                raise ValueError("裁决与已有人工决定不一致")
    # 同一次拼接的分句也要相互检查，不能因为共用依据编号而跳过。
    alternatives = statements.copy()
    for ref, value in evidence.items():
        if ref not in basis:
            alternatives.update(_source_statements(value))
    for statement in statements:
        _check_conflicts(statement, item, alternatives)
    return resolution.strip()


def _check_conflicts(statement, item, alternatives):
    numbers = re.findall(r"\d+(?:\.\d+)?", statement)
    for alternative in alternatives:
        if _canonical_decision(alternative) == statement or len(_terms(alternative) & _terms(statement)) < 2:
            continue
        other_numbers = re.findall(r"\d+(?:\.\d+)?", alternative)
        if (numbers and other_numbers and numbers != other_numbers
                or bool(re.search(r"不(?:得|允许|支持|应|能)|禁止", alternative))
                != bool(re.search(r"不(?:得|允许|支持|应|能)|禁止", statement))):
            if _relevant(item["text"], alternative):
                raise ValueError("已确认依据之间可能冲突")


def _validate_item(row, item, context):
    action = row.get("action")
    if action == "resolved":
        _resolution(row, item, context)
    elif action == "engineering":
        basis, choice, reason = row.get("basis_ids"), row.get("resolution"), row.get("reason")
        evidence = context["evidence"]
        if (not _internal_implementation(item["text"])
                or not isinstance(choice, str) or not choice.strip() or EXTERNAL_BEHAVIOR.search(choice)
                or not isinstance(reason, str) or not reason.strip()
                or not isinstance(basis, list) or not basis
                or any(not isinstance(ref, str) or ref not in evidence for ref in basis)
                or not any(_relevant(item["text"], evidence[ref]) for ref in basis)
                or not _relevant(item["text"], choice)
                or re.search(r"待定|待确认|按假设|暂且|看情况", choice)):
            raise ValueError("工程裁决只处理纯内部实现，须有相关已确认依据及具体取舍")
        for ref, text in evidence.items():
            heading = context.get("evidence_scope", {}).get(ref, "")
            if ((ref.startswith(("Q-", "OBJ-")) and _equivalent(item["text"], heading))
                    or any(IMPLEMENTATION.search(line) and _relevant(item["text"], line)
                           and re.search(r"必须|只能|一律|禁|不得|限定", line)
                           for line in re.split(r"[\n。；;！!]", text))):
                raise ValueError("已有明确约束或人工答复，须按原文裁决")
    elif action == "merge":
        target = next((card for card in context.get("pending_cards", [])
                       if card["id"] == row.get("target_id")), None)
        if not target or target["id"] == item["id"] or not _merge_compatible(item["text"], target["text"]):
            raise ValueError("须指向内容等价的已有待答卡片")
    elif action == "human":
        questions = row.get("questions")
        if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
            raise ValueError("人工门最多拆成三道独立问题")
        vocabulary = (" ".join(context["evidence"].values()) + " "
                      + str(item.get("text") or "") + " "
                      + " ".join(card.get("text", "") for card in context.get("pending_cards", [])))
        for question in questions:
            if not isinstance(question, dict):
                raise ValueError("人工题干必须是结构化对象")
            try:
                text = normalize_question(question, "questions.text")["text"]
            except ContractError as error:
                raise ValueError(error.message) from error
            if not plain_field_question(text, vocabulary):
                raise ValueError("人工题干必须是不含内部实现细节的业务问题")
            question["text"] = text
            options = question.get("options", [])
            if not isinstance(options, list) or any(
                    not plain_field_question(option, vocabulary)
                    or re.search(r"最小范围|完整范围|待定|终端用户|非技术用户", option)
                    for option in options):
                raise ValueError("选项不得包含内部术语或空泛范围模板")
            if options and (not 2 <= len(options) <= 6
                            or len({_question_key(option) for option in options}) != len(options)):
                raise ValueError("选项必须独立且不重复；填写题使用空选项")
    elif action == "discuss" and context.get("final_gate"):
        raise ValueError(FINAL_REPAIR)
    elif action != "discuss":
        raise ValueError("未知整理动作")


def _review_rows(data, ids):
    rows = data.get("items") if isinstance(data, dict) else None
    results = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] in ids:
                identifier = row["id"]
                results[identifier] = None if identifier in results else row
    return results


def validate_review(data, context):
    """严格校验一份完整评审；运行时使用同一套逐行校验。"""
    items = {row["id"]: row for row in context["items"]}
    rows = _review_rows(data, items)
    try:
        if len(data["items"]) != len(items):
            raise ValueError("讨论整理必须逐项返回原编号")
        for identifier, item in items.items():
            if not rows.get(identifier):
                raise ValueError("讨论整理必须逐项返回原编号")
            _validate_item(rows[identifier], item, context)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise ContractError("INVALID_HUMAN_REVIEW", str(error), "items") from error
    return data


def _review_evidence(board):
    evidence = {"IDEA": board.idea, **{f"C-{i}": text for i, text in enumerate(board.constraints)}}
    scope = {}
    for row in board.open_questions + board.objections:
        if (row.get("owner") == "human" or row.get("decided_by") == "human") and row.get("resolution"):
            if not row.get("duplicate_of"):
                evidence[row["id"]] = row["resolution"]
                scope[row["id"]] = row["text"]
    for decision in board.decisions:
        if decision.get("decider") == "human" and decision.get("choice"):
            evidence[decision["id"]] = decision["choice"]
            scope[decision["id"]] = decision["scope"]
    return evidence, scope


def _commit_review(board, row, result, events, by_id, ledger=None):
    action = result["action"]
    if action in {"resolved", "engineering"}:
        engineering = action == "engineering"
        owner = "system:architecture" if engineering else "system:discussion"
        row.update(resolution=result["resolution"].strip(),
                   resolution_basis_ids=list(result["basis_ids"]), owner=owner, triage="resolved")
        if row["id"].startswith("OBJ-"):
            row.update(status="resolved", outcome="discussion", decided_by=owner)
        reason = "依据：" + ", ".join(result["basis_ids"])
        if engineering:
            reason += "。取舍：" + result["reason"].strip()
        board.add_decision(scope=f"{'工程' if engineering else '讨论'}裁决 {row['id']}",
                           choice=row["resolution"], reason=reason, decider=owner)
        if ledger is not None:
            ledger.set_fields(row["id"], [{"key": "decision", "text": row["text"],
                                           "impact": str(result.get("impact") or "")}])
            ledger.cover(row["id"], "decision",
                         kind="evidence" if not engineering else "engineering",
                         value=row["resolution"],
                         ref=",".join(result["basis_ids"]), actor=owner)
            ledger.mark(row["id"], "covered")
            ledger.save()
    elif action == "merge":
        link_duplicate(row, by_id[result["target_id"]], by_id, board, events)
        if ledger is not None:
            ledger.mark(row["id"], "merged")
            ledger.save()
    elif action == "human":
        if ledger is None:
            row.update(gate_children=[], triage="delegated")
            for question in result["questions"]:
                child = board.add_question(question["text"], source="discussion",
                                           blocking=is_blocking(row))
                child.update(human_ready=True, parent_id=row["id"], original=row["text"],
                             options=[{"key": chr(65 + i), "text": text}
                                      for i, text in enumerate(question.get("options", []))])
                by_id[child["id"]] = child
                row["gate_children"].append(child["id"])
            merge_duplicates(board, events)
        else:
            _commit_human_fields(ledger, board, row, result, by_id, events)
    else:
        row["triage"] = "needs_discussion"
        row["reviewed_stage"] = board.stage


def _clean_question(row):
    try:
        value = normalize_question(row["text"], "question.text")
    except ContractError:
        return f"请补充 {row['id']} 对应的待确认要求。"
    text = value["text"] if isinstance(value, dict) else value
    return re.sub(r"^\s*(?:[\[【]?\b(?:Q|OBJ|CLM|DEC)-\d+\b[\]】]?\s*[:：、.\-]\s*)+",
                  "", text).strip() or f"请补充 {row['id']} 对应的待确认要求。"


def _settled(row):
    return bool(row.get("resolution") or row.get("status") == "resolved"
                or row.get("duplicate_of"))


def _gate_pending(ledger, item_id):
    return any(row["item_id"] == item_id and row["status"] == "pending"
               for row in ledger.data["requests"].values())


def _clear_review_error(row, status):
    row.pop("review_error", None)
    if row.get("triage") == "technical_error":
        row["triage"] = status


def gate_cover_from_answers(board, ledger):
    """把人工答复回填到账本；按请求编号对应，重复提交幂等。"""
    if ledger is None:
        return
    rows = {row["id"]: row for row in board.open_questions + board.objections}
    changed = False
    for request in list(ledger.data["requests"].values()):
        if request["status"] != "pending":
            continue
        row = rows.get(request["id"])
        if row is None or not row.get("resolution"):
            continue
        try:
            ledger.answer(request["id"], row["resolution"])
            changed = True
        except (KeyError, ValueError):
            continue
    for item_id, row in rows.items():
        entry = ledger.item(item_id) or {}
        merged = row.get("duplicate_of") or entry.get("status") == "merged"
        if merged or _settled(row) or ledger.is_covered(item_id):
            status = "merged" if merged else "covered"
            _clear_review_error(row, "duplicate" if merged else "resolved")
            if item_id in ledger.data["failures"] or (entry and entry.get("status") != status):
                ledger.mark(item_id, status)
                changed = True
    if changed:
        ledger.save()


def gate_failure_message(failures):
    ids = "、".join(row["item_id"] for row in failures[:8])
    more = "…" if len(failures) > 8 else ""
    return (f"内部整理未完成：{len(failures)} 项（{ids}{more}）。"
            "这些不是需要你回答的业务问题；点「重试」只会重做这些条目，"
            "已确认的答复不会重复询问。")


def _ensure_gate_child(board, parent, field, by_id):
    """按账本字段建立或用同一个编号重建子问题，保证重试后答复仍能对上。"""
    child = by_id.get(str(field.get("child_id") or ""))
    if child is None:
        known = {row["id"] for row in board.open_questions}
        forced = str(field.get("child_id") or "")
        child = board.add_question(field["text"], source="gate",
                                   blocking=is_blocking(parent),
                                   question_id=forced if forced and forced not in known else None)
        child.update(human_ready=True, parent_id=parent["id"],
                     original=parent["text"],
                     options=[{"key": chr(65 + i), "text": text}
                              for i, text in enumerate(field.get("options") or [])])
        by_id[child["id"]] = child
    field["child_id"] = child["id"]
    children = parent.setdefault("gate_children", [])
    if child["id"] not in children:
        children.append(child["id"])
    parent.update(triage="delegated")
    return child


def _ensure_gate_request(ledger, field, child_id, item_id, text=None):
    if field.get("coverage"):
        return
    request = ledger.data["requests"].get(child_id)
    if request is None:
        ledger.data["requests"][child_id] = {
            "id": child_id, "item_id": item_id, "field_key": field["key"],
            "text": text or field["text"], "options": [],
            "status": "pending", "created_at": now_iso(),
        }
        ledger.data["version"] += 1


def _apply_ledger_state(board, ledger, by_id, events, persist):
    """重试时先恢复账本：待答字段重建卡片，已覆盖条目直接复用决定。"""
    for item_id, entry in list(ledger.data["items"].items()):
        row = by_id.get(item_id)
        if row is None or _settled(row) or entry.get("status") == "merged":
            continue
        pending = [field for field in entry.get("fields", [])
                   if not field.get("coverage")
                   and ledger.data["requests"].get(str(field.get("child_id") or ""), {}).get("status") == "pending"]
        if pending:
            ledger.mark(item_id, "delegated")
            _clear_review_error(row, "delegated")
            for field in pending:
                if str(field.get("child_id") or "") == item_id:
                    row.update(human_ready=True, triage="needs_human")
                    continue
                child = _ensure_gate_child(board, row, field, by_id)
                _ensure_gate_request(ledger, field, child["id"], item_id)
        elif ledger.is_covered(item_id):
            ledger.mark(item_id, "covered")
            _clear_review_error(row, "resolved")
            values = [field["coverage"]["value"] for field in entry["fields"]
                      if field.get("coverage")]
            row.update(resolution="；".join(values), owner="system:gate", triage="resolved")
            if item_id.startswith("OBJ-"):
                row.update(status="resolved", outcome="discussion", decided_by="system:gate")
            events.emit("system", "gate_coverage_reused",
                        f"{item_id} 复用已有字段决定",
                        object_type="question", object_id=item_id, version=board.version)
        if persist:
            persist()


def _register_single_field(ledger, row, *, key="answer"):
    """没有模型拆解的条目（事实题、fallback）也按一个字段记账。"""
    stored = ledger.set_fields(row["id"], [{"key": key, "text": row["text"],
                                           "impact": "原始条目未拆解"}])
    if not stored:
        return
    field = stored[0]
    field["child_id"] = row["id"]
    _ensure_gate_request(ledger, field, row["id"], row["id"], text=row["text"])
    ledger.mark(row["id"], "delegated")
    ledger.save()


def _commit_human_fields(ledger, board, row, result, by_id, events):
    questions = result.get("questions") or []
    fields = [{"key": str(item.get("key") or ""), "text": item["text"],
               "impact": str(item.get("impact") or ""),
               "options": list(item.get("options") or [])}
              for item in questions if isinstance(item, dict) and item.get("text")]
    gaps = unmapped_clauses(row["text"], [field["text"] for field in fields])
    for gap in gaps:
        fields.append({"key": "", "text": gap, "impact": "原文片段未被拆解", "fallback": True})
    if not fields:
        fields = [{"key": "", "text": row["text"], "impact": "模型未给出字段", "fallback": True}]
    stored = ledger.set_fields(row["id"], fields)
    ledger.set_unmapped(row["id"], [])
    row.update(gate_children=[], triage="delegated")
    for field in stored:
        if field.get("coverage"):
            continue
        child = _ensure_gate_child(board, row, field, by_id)
        _ensure_gate_request(ledger, field, child["id"], row["id"])
    merge_duplicates(board, events)
    ledger.mark(row["id"], "covered" if ledger.is_covered(row["id"]) else "delegated")
    ledger.save()


def _fail_row(ledger, row, events, reason, persist):
    if ledger is not None:
        ledger.fail(row["id"], reason)
        ledger.save()
    row.update(triage="technical_error", review_error=str(reason))
    events.emit("system", "gate_item_failed", f"{row['id']} 内部整理失败：{reason}",
                object_type="question", object_id=row["id"])
    if persist:
        persist()


def prepare_human_gate(board, agent, events, *, persist=None, final=True, ledger=None):
    """收敛前给每个未裁决的阻断项安排可答的人工入口。

    模型只提出候选拆解；程序用账本判断“必需字段是否都有覆盖”。
    整理失败的条目单独记为技术故障，不伪装成业务卡，也不挡住同批已通过的决定。
    """
    by_id = {row["id"]: row for row in board.open_questions + board.objections}
    for row in by_id.values():
        if not row.get("resolution"):
            row["text"] = _clean_question(row)
    merge_duplicates(board, events)
    evidence, scope = _review_evidence(board)
    vocabulary = " ".join(evidence.values())

    blocking_rows = [row for row in by_id.values() if is_blocking(row) and not _settled(row)]
    if ledger is not None:
        ledger.sync_items(blocking_rows)
        ledger.save()
        _apply_ledger_state(board, ledger, by_id, events, persist)
        gate_cover_from_answers(board, ledger)

    def ready_cards():
        return [row for row in by_id.values() if row.get("human_ready") and not (
            row.get("resolution") or row.get("duplicate_of") or row.get("gate_children"))]

    def eligible(row):
        return not (_settled(row) or row.get("gate_children") or row.get("human_ready")
                    or row.get("duplicate_of"))

    candidates = []
    for row in by_id.values():
        if not eligible(row) or row.get("triage") == "advisory":
            continue
        if ledger is not None:
            if ledger.is_covered(row["id"]) or _gate_pending(ledger, row["id"]):
                continue
            if ledger.item(row["id"]) and ledger.item(row["id"]).get("status") == "merged":
                continue
            ledger.clear_failure(row["id"])
            _clear_review_error(row, "needs_discussion")
        text = row["text"]
        if (row["id"].startswith("Q-") and USER_FACT.search(text)
                and plain_question(text, vocabulary) and not re.search(r"还是|或者|或是|是否", text)
                and not any(_terms(text) & _terms(scope.get(ref, "") + " " + value)
                            for ref, value in evidence.items())):
            row.update(triage="needs_human", human_ready=True, options=[])
            if ledger is not None:
                _register_single_field(ledger, row)
            if persist:
                persist()
            continue
        if is_blocking(row):
            candidates.append(row)

    def submit(batch, errors=None):
        context = {"items": [{"id": row["id"], "text": row["text"],
                              "consequence": row.get("consequence", "")} for row in batch],
                   "evidence": evidence, "evidence_scope": scope, "decisions": board.decisions,
                   "pending_cards": [{"id": row["id"], "text": row["text"]} for row in ready_cards()],
                   "answered_questions": [{"id": ref, "text": text, "answer": evidence[ref]}
                                          for ref, text in scope.items()
                                          if ref.startswith(("Q-", "OBJ-"))],
                   "options": board.options, "stage": board.stage, "final_gate": final}
        if errors:
            context["repair_errors"] = errors
        try:
            raw = agent.respond("human_review", role_card("tech"), deepcopy(context))
        except Exception as error:
            reason = f"模型调用失败：{type(error).__name__}: {error}"
            for row in batch:
                _fail_row(ledger, row, events, reason, persist)
            return {}
        results = _review_rows(raw, {row["id"] for row in batch})
        if not results:
            for row in batch:
                _fail_row(ledger, row, events, "模型未返回任何可识别的评审项", persist)
            return {}
        failed = {}
        for row, item in zip(batch, context["items"]):
            if not eligible(row):
                continue
            identifier = row["id"]
            result = results.get(identifier)
            if result is None:
                failed[identifier] = "模型未返回该条目"
                continue
            action = result.get("action")
            if action == "discuss":
                if not final:
                    row["triage"] = "needs_discussion"
                    if persist:
                        persist()
                    continue
                if identifier.startswith("OBJ-") or not errors:
                    failed[identifier] = FINAL_REPAIR
                    continue
                row["triage"] = "delegated"
                fallback = {"action": "human",
                            "questions": [{"text": row["text"],
                                           "impact": "模型未能拆解为字段"}]}
                if ledger is not None:
                    _commit_human_fields(ledger, board, row, fallback, by_id, events)
                else:
                    _commit_review(board, row, fallback, events, by_id, None)
                if persist:
                    persist()
                continue
            try:
                _validate_item(result, item, context)
            except ValueError as error:
                if action == "merge" and "内容等价" in str(error):
                    # 合并建议无把握：两个候选都保留，交给用户分别确认。
                    row["triage"] = "delegated"
                    fallback = {"action": "human",
                                "questions": [{"text": row["text"],
                                               "impact": "无法确认与已有卡片等价"}]}
                    if ledger is not None:
                        _commit_human_fields(ledger, board, row, fallback, by_id, events)
                    else:
                        _commit_review(board, row, fallback, events, by_id, None)
                    if persist:
                        persist()
                    continue
                failed[identifier] = str(error)
                if final and action == "resolved":
                    failed[identifier] += "。" + FINAL_REPAIR
                continue
            try:
                _commit_review(board, row, result, events, by_id, ledger)
            except (KeyError, ValueError) as error:
                failed[identifier] = f"提交失败：{error}"
                continue
            if persist:
                persist()
        return failed

    for start in range(0, len(candidates), BATCH_SIZE):
        batch = [row for row in candidates[start:start + BATCH_SIZE] if eligible(row)]
        if not batch:
            continue
        errors = submit(batch)
        for _ in range(ROW_RETRIES):
            retry = [row for row in batch if row["id"] in errors and eligible(row)]
            if not retry:
                break
            errors = submit(retry, errors)
        for row in batch:
            if row["id"] in errors and eligible(row):
                _fail_row(ledger, row, events, errors[row["id"]], persist)

    if ledger is not None:
        _apply_ledger_state(board, ledger, by_id, events, persist)
        ledger.save()
    merge_duplicates(board, events)
    apply_gate_answers(board, {})
    gate_cover_from_answers(board, ledger)


def apply_gate_answers(board, answers):
    for row in board.open_questions + board.unresolved_blocking():
        answer = str(answers.get(row["id"]) or "").strip()
        if (row.get("human_ready") and not row.get("duplicate_of") and not row.get("gate_children")
                and answer and not row.get("resolution")):
            if row["id"].startswith("OBJ-"):
                board.resolve_objection(row["id"], answer)
            else:
                board.resolve_question(row["id"], answer, owner="human")
            board.add_decision(scope=f"澄清 {row['id']}", choice=answer, reason="人工答复", decider="human")
    by_id = {row["id"]: row for row in board.open_questions + board.objections}
    changed = True
    while changed:
        changed = False
        for row in by_id.values():
            if row.get("resolution"):
                continue
            canonical = by_id.get(row.get("duplicate_of"))
            children = [by_id.get(i) for i in row.get("gate_children", [])]
            if canonical and canonical.get("resolution"):
                row["resolution"] = canonical["resolution"]
                row["owner"] = canonical.get("owner") or canonical.get("decided_by")
                if canonical.get("resolution_basis_ids"):
                    row["resolution_basis_ids"] = list(canonical["resolution_basis_ids"])
                if row["id"].startswith("OBJ-"):
                    row.update(status="resolved", outcome=canonical.get("outcome") or "system",
                               decided_by=row["owner"])
                changed = True
            elif children and all(child and child.get("resolution") and (
                    child.get("owner") in {"human", "human:assumed"}
                    or child.get("resolution_basis_ids")) for child in children):
                resolution = "；".join(f"{child['text']} {child['resolution']}" for child in children)
                owner = ("human:assumed" if any(child.get("owner") == "human:assumed" for child in children)
                         else "human" if all(child.get("owner") == "human" for child in children)
                         else "system:discussion")
                if row["id"].startswith("OBJ-"):
                    board.resolve_objection(row["id"], resolution, decider=owner)
                else:
                    board.resolve_question(row["id"], resolution, owner=owner)
                board.add_decision(scope=f"人工裁决 {row['id']}", choice=resolution,
                                   reason="拆分问题逐项答复：" + ", ".join(row["gate_children"]), decider=owner)
                changed = True
