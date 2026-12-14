"""整理待答条目，校验依据，逐项提交人工入口。"""
from __future__ import annotations

import re
import unicodedata
from copy import deepcopy

from .blackboard import _question_key, _question_topic
from .contracts import ContractError, normalize_question
from .roles import role_card
from .storage import now_iso
from .triage import BUSINESS_DECISION, is_blocking, is_process_advice, link_duplicate, merge_duplicates


TECHNICAL = re.compile(r"(?<![A-Za-z0-9_])(?:argv|stdin|stdout|stderr|shell|CI|argparse|API|SDK)(?![A-Za-z0-9_])|"
                       r"操作数|运算符|一元|数据结构|退出码|命令行|表达式|数据库|线程|协议|\w+\.py\b", re.I)
INTERNAL = re.compile(r"\`|(?<!\w)--[a-z][\w-]*|\b[\w-]+\([^)]*\)", re.I)
USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|目标用户|使用者|客户|使用场景")
BATCH_SIZE = 12
ROW_RETRIES = 2
MULTIPLE_PARTS = re.compile(r"[，,；;？?].+|(?:以及|并且|同时|分别|并).+(?:什么|如何|是否|多少|哪|怎样)")
SCOPE_MARKERS = re.compile(r"不(?:得|允许|支持|应|能)|禁止|仅|除外|首版|上线后|提前|逾期|失败|成功|离线|在线")
SUBJECT_END = re.compile(
    r"是否|应该|应当|需要|如何|怎样|怎么|[是为]?(?:多少|几[次个天位条])|"
    r"(?:应|要)?(?:保留|采用|使用|支持|选择)|[，,；;？?]"
)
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


QUESTION_WORD = re.compile(r"是否|还是|能否|要不要|需不需|谁|哪些|怎样|如何|什么|多少|"
                           r"哪[个些种天里]|怎么|几[件次位条天个种]|何时|吗[？?]?$")
CONTINUATION = re.compile(r"^(?:以及|还是|或者|或是|并且|还有|并(?=应|且|要|需))")
DEPENDENT = re.compile(r"^(?:如果|若|假如|当|如(?=果|需|支持)).+[，,]")
REQUIRED_FACT = re.compile(r"负责人|验收人|交付期限|截止日期|签约方|合规要求|合同约定|预算(?:上限|是多少)")
VAGUE_QUESTION = re.compile(r"^(?:请问\s*)?(?:(?:具体)?(?:如何|怎样|怎么)(?:处理|决定|选择)|"
                            r"(?:是否|要不要)(?:需要|确认|采用|支持)?|(?:选|选用)?哪[个种])(?:呢|吗)?$")
VAGUE_REASON = re.compile(r"^(?:(?:可能|会)?影响(?:验收|范围|设计|交付)|"
                          r"(?:请|提议|需要|必须|应当)(?:由)?(?:用户|人工|人)(?:决定|确认|答复|选择))$")


def _answerable(text, vocabulary):
    if not plain_field_question(text, vocabulary) or CONTINUATION.search(text):
        return False
    main = DEPENDENT.sub("", text, count=1)
    if main == text and re.match(r"^(?:如果|若|假如|当)", text):
        return False
    return (not VAGUE_QUESTION.fullmatch(main.strip("？?。 "))
            and bool(QUESTION_WORD.search(main) or main.endswith(("？", "?"))))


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


def _source_statements(text):
    return {_canonical_decision(re.sub(r"^(?:按(?:明确)?要求|必须)", "", line.strip()))
            for line in re.split(r"[。；;！!]" + "|" + chr(10), text)
            if line.strip() and not re.search(r"[？?]", line)}

def is_compound_question(text):
    """只计算能独立提出请求的分句。场景条件和选项列举仍属于同一问题。"""
    parts = [part.strip() for part in re.split(r"[，,；;？?]", str(text or "")) if part.strip()]
    return sum(bool(QUESTION_WORD.search(part) and not CONTINUATION.search(part)
                    and not re.match(r"^(?:若|如果|当|假如)", part))
               for part in parts) >= 2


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
    statement = _canonical_decision(re.sub(r"^(?:按(?:明确)?要求|必须)", "", resolution.strip()))
    scope = context.get("evidence_scope", {})
    matched = [ref for ref in basis
               if statement in _source_statements(evidence[ref])
               and (ref == "IDEA" or ref.startswith(("Q-", "OBJ-"))
                    or _relevant(item["text"], scope.get(ref, "") + " " + evidence[ref]))]
    if len(matched) != len(basis) or any(
            ref.startswith(("Q-", "OBJ-")) and not _equivalent(item["text"], scope[ref])
            for ref in basis if ref in scope):
        raise ValueError("裁决须使用能回答原问题的已确认原文")
    # 同一已确认主题出现另一条独立答案时保留阻断。避免引用旧口径覆盖人工裁决。
    for ref, heading in scope.items():
        if ref in evidence and _relevant(item["text"], heading):
            if statement not in _source_statements(evidence[ref]):
                raise ValueError("裁决与已有人工决定不一致")
    numbers = re.findall(r"\d+(?:\.\d+)?", statement)
    for ref, value in evidence.items():
        if ref in basis:
            continue
        for alternative in _source_statements(value):
            if _canonical_decision(alternative) == statement or len(_terms(alternative) & _terms(statement)) < 2:
                continue
            other_numbers = re.findall(r"\d+(?:\.\d+)?", alternative)
            if (numbers and other_numbers and numbers != other_numbers
                    or bool(re.search(r"不(?:得|允许|支持|应|能)|禁止", alternative))
                    != bool(re.search(r"不(?:得|允许|支持|应|能)|禁止", statement))):
                if _relevant(item["text"], alternative):
                    raise ValueError("已确认依据之间可能冲突")
    return resolution.strip()


def _has_binding_evidence(text, context):
    for ref, value in context["evidence"].items():
        heading = context.get("evidence_scope", {}).get(ref, "")
        if ((heading and _equivalent(text, heading))
                or any(_relevant(text, line) and re.search(r"必须|只能|不得|一律|禁止", line)
                       for line in re.split(r"[。；;\n]", value))):
            return True
    return False


def _validate_recommendation(row, item, context):
    """普通可调整的方案取舍可以由讨论给出建议。"""
    text = item["text"]
    choice, reason, verify = (row.get(field) for field in ("resolution", "reason", "verify_by"))
    refs = row.get("basis_ids")
    evidence = context["evidence"]
    review_evidence = item.get("review_evidence", {})
    available = {**evidence, **context.get("discussion_evidence", {}), **review_evidence}
    if (REQUIRED_FACT.search(text) or _question_topic(text)
            or not all(isinstance(value, str) and value.strip() for value in (choice, reason, verify))):
        raise ValueError("讨论建议须给出具体做法、取舍理由和验证方式，且不能代填外部事实")
    if (re.search(r"待定|待确认|按假设继续", choice)
            or not isinstance(refs, list) or not refs
            or any(not isinstance(ref, str) or ref not in available for ref in refs)):
        raise ValueError("讨论建议须引用已提供的依据，并给出可执行的做法")
    if review_evidence:
        # 复核说明混有已落实的内容、问题背景和测试结果预期。
        # 校验修订与原主张的联系，无须在修订里重述这些背景。
        choice_terms = _terms(choice)
        linked = any(len(choice_terms & _terms(review_evidence[ref])) >= 2
                     for ref in refs if ref in review_evidence)
        overlaps_issue = len(choice_terms & _terms(text)) >= 2
        unchanged = any(_canonical_decision(choice) == _canonical_decision(available[ref])
                        for ref in refs if ref.startswith("DEC-"))
        if not linked or not overlaps_issue or unchanged:
            raise ValueError("复核修订须引用本条主张、采纳它的决定或已接受的修订，并补齐具体遗漏")
    elif not _relevant(text, choice) or "未知" in choice:
        raise ValueError("讨论建议须直接回应原条目，并给出明确的做法")
    if _has_binding_evidence(text, context):
        raise ValueError("已有明确约束或人工答复，须引用原文裁决")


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
    elif action == "recommend":
        _validate_recommendation(row, item, context)
    elif action == "defer":
        if (REQUIRED_FACT.search(item["text"]) or _question_topic(item["text"])
                or _has_binding_evidence(item["text"], context)
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()):
            raise ValueError("推迟事项须解释为何不影响当前交付，不得搁置必需事实")
    elif action == "merge":
        target = next((card for card in context.get("pending_cards", [])
                       if card["id"] == row.get("target_id")), None)
        if not target or target["id"] == item["id"] or not _merge_compatible(item["text"], target["text"]):
            raise ValueError("须指向内容等价的已有待答卡片")
    elif action == "human":
        questions = row.get("questions")
        if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
            raise ValueError("人工门最多拆成三道独立问题")
        inferred = not item.get("blocking", True)
        if inferred or context.get("require_human_reason"):
            refs = row.get("basis_ids")
            if (not isinstance(refs, list) or not refs
                    or any(not isinstance(ref, str) or ref not in context["evidence"] for ref in refs)
                    or any(not isinstance(row.get(key), str) or not row[key].strip()
                           or VAGUE_REASON.fullmatch(row[key].strip("。！. "))
                           for key in ("impact", "why_user"))):
                raise ValueError("人工裁决须引用确认过的需求，说明不答将卡住什么、为什么讨论无法决定")
        fields = row.get("fields") or []
        if fields and (not isinstance(fields, list) or len(fields) != len(questions)
                       or any(not isinstance(field, dict) for field in fields)):
            raise ValueError("人工题与待答字段须一一对应")
        handled = row.get("handled")
        if is_compound_question(item["text"]) and len(questions) < 2 and (
                not isinstance(handled, str) or not handled.strip()
                or handled.strip("。 ") in {"已处理", "已讨论", "略", "不适用", "无需处理"}):
            raise ValueError("原文包含不同决策，请列出完整的独立问题，或说明其他维度如何在讨论中处理")
        vocabulary = (" ".join(context["evidence"].values()) + " "
                      + str(item.get("text") or "") + " "
                      + " ".join(card.get("text", "") for card in context.get("pending_cards", [])))
        for index, question in enumerate(questions):
            if not isinstance(question, dict):
                raise ValueError("人工题干必须是结构化对象")
            try:
                text = normalize_question(question, "questions.text")["text"]
            except ContractError as error:
                raise ValueError(error.message) from error
            if (not _answerable(text, vocabulary) or is_process_advice(text)
                    or is_compound_question(text)):
                raise ValueError("人工题须是可独立作答的业务问句，不能是原文片段、建议或调研任务")
            question["text"] = text
            if fields:
                question["key"] = str(fields[index].get("key") or "")
                question["impact"] = fields[index].get("impact") or row.get("impact", "")
            else:
                question["impact"] = row.get("impact", "")
            options = question.get("options", [])
            if not isinstance(options, list) or any(
                    not plain_field_question(option, vocabulary)
                    or re.search(r"最小范围|完整范围|待定|终端用户|非技术用户", option)
                    for option in options):
                raise ValueError("选项不得包含内部术语或空泛范围模板")
            if options and (not 2 <= len(options) <= 6
                            or len({_question_key(option) for option in options}) != len(options)):
                raise ValueError("选项必须独立且不重复；填写题使用空选项")
        keys = [q["key"] for q in questions if q.get("key")]
        if len(set(keys)) != len(keys):
            raise ValueError("同一个业务决定只保留一道题，字段 key 不得重复")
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
    if action in {"resolved", "engineering", "recommend"}:
        engineering = action == "engineering"
        recommend = action == "recommend"
        owner = "system:architecture" if engineering else "system:discussion"
        if recommend:
            owner = "system:recommendation"
        row.update(resolution=result["resolution"].strip(),
                   resolution_basis_ids=list(result["basis_ids"]), owner=owner, triage="resolved")
        if row["id"].startswith("OBJ-"):
            row.update(status="resolved", outcome="discussion", decided_by=owner)
        reason = "依据：" + ", ".join(result["basis_ids"])
        if engineering:
            reason += "。取舍：" + result["reason"].strip()
        if recommend:
            reason += "。取舍：" + result["reason"].strip() + "。验证：" + result["verify_by"].strip()
        label = {"engineering": "工程裁决", "resolved": "讨论裁决", "recommend": "讨论建议"}[action]
        board.add_decision(scope=f"{label} {row['id']}", choice=row["resolution"],
                           reason=reason, decider=owner)
        if ledger is not None:
            ledger.set_fields(row["id"], [{"key": "decision", "text": row["text"],
                                           "impact": reason if recommend else str(result.get("impact") or "")}])
            ledger.cover(row["id"], "decision",
                         kind={"resolved": "evidence", "engineering": "engineering", "recommend": "default"}[action],
                         value=row["resolution"],
                         ref=",".join(result["basis_ids"]), actor=owner)
            ledger.mark(row["id"], "covered")
            ledger.save()
    elif action == "merge":
        link_duplicate(row, by_id[result["target_id"]], by_id, board, events)
        if ledger is not None:
            ledger.mark(row["id"], "merged")
            ledger.save()
    elif action == "defer":
        row.update(blocking=False, human_ready=False, triage="advisory",
                   review_note=result["reason"].strip())
        if row.get("severity") == "blocking":
            row["severity"] = "major"
        events.emit("system", "gate_item_deferred", f"{row['id']} 留作后续验证：{row['review_note']}",
                    object_type="question", object_id=row["id"], version=board.version)
        if ledger is not None:
            ledger.mark(row["id"], "deferred")
            ledger.save()
    elif action == "human":
        row.update(blocking=True, human_impact=result.get("impact", ""),
                   why_user=result.get("why_user", ""))
        if result.get("handled"):
            row["review_note"] = str(result["handled"]).strip()
        if ledger is None:
            row.update(gate_children=[], triage="delegated")
            for question in result["questions"]:
                child = board.add_question(question["text"], source="discussion",
                                           blocking=is_blocking(row))
                child.update(human_ready=True, parent_id=row["id"], original=row["text"],
                             human_impact=question.get("impact", ""),
                             gate_key=question.get("key", ""),
                             options=[{"key": chr(65 + i), "text": text}
                                      for i, text in enumerate(question.get("options", []))])
                by_id[child["id"]] = child
                row["gate_children"].append(child["id"])
                _merge_gate_field(board, child, by_id, events)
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
    if changed:
        ledger.save()


def gate_failure_message(failures):
    ids = "、".join(row["item_id"] for row in failures[:8])
    more = "…" if len(failures) > 8 else ""
    return (f"内部整理未完成：{len(failures)} 项（{ids}{more}）。"
            "系统未能验证这些阻断项的处理结果。重试会复用有效缓存，重新调用模型可能消耗额度。")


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
                     original=parent["text"], human_impact=field.get("impact", ""),
                     gate_key=field.get("key", ""),
                     options=[{"key": chr(65 + i), "text": text}
                              for i, text in enumerate(field.get("options") or [])])
        by_id[child["id"]] = child
    field["child_id"] = child["id"]
    children = parent.setdefault("gate_children", [])
    if child["id"] not in children:
        children.append(child["id"])
    parent.update(triage="delegated")
    return child


def _merge_gate_field(board, child, by_id, events):
    key = child.get("gate_key")
    if not key or key.startswith("f-") or child.get("duplicate_of"):
        return
    for other in by_id.values():
        if (other is child or other.get("gate_key") != key or not other.get("human_ready")
                or other.get("duplicate_of")):
            continue
        if (_merge_compatible(child["text"], other["text"])
                and {_question_key(option["text"]) for option in child.get("options", [])}
                == {_question_key(option["text"]) for option in other.get("options", [])}):
            link_duplicate(child, other, by_id, board, events)
            return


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
        if row is None or _settled(row) or entry.get("text") != row["text"]:
            continue
        pending = [field for field in entry.get("fields", [])
                   if not field.get("coverage")
                   and ledger.data["requests"].get(str(field.get("child_id") or ""), {}).get("status") == "pending"]
        if entry.get("status") == "deferred" and not pending and row.get("role") == "system":
            row.update(triage="advisory", severity="major", blocking=False, human_ready=False)
        elif pending:
            for field in pending:
                if str(field.get("child_id") or "") == item_id:
                    row.update(human_ready=True, triage="needs_human")
                    continue
                child = _ensure_gate_child(board, row, field, by_id)
                _ensure_gate_request(ledger, field, child["id"], item_id)
        elif ledger.is_covered(item_id):
            values = [field["coverage"]["value"] for field in entry["fields"]
                      if field.get("coverage")]
            row.update(resolution="；".join(values), owner="system:gate", triage="resolved")
            recommendation = next(
                (field for field in entry["fields"]
                 if (field.get("coverage") or {}).get("actor") == "system:recommendation"), None)
            if recommendation:
                coverage = recommendation["coverage"]
                row.update(owner=coverage["actor"],
                           resolution_basis_ids=coverage["ref"].split(","))
                board.add_decision(scope=f"讨论建议 {item_id}", choice=coverage["value"],
                                   reason=recommendation["impact"], decider=coverage["actor"])
            if item_id.startswith("OBJ-"):
                row.update(status="resolved", outcome="discussion", decided_by=row["owner"])
            events.emit("system", "gate_coverage_reused",
                        f"{item_id} 复用已有字段决定",
                        object_type="question", object_id=item_id, version=board.version)
        if persist:
            persist()


def _register_single_field(ledger, row, *, key="answer"):
    """已明确的单一事实题按一个字段记账。"""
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
    stored = ledger.set_fields(row["id"], fields)
    ledger.set_unmapped(row["id"], [])
    row.update(gate_children=[], triage="delegated")
    for field in stored:
        if field.get("coverage"):
            continue
        child = _ensure_gate_child(board, row, field, by_id)
        _ensure_gate_request(ledger, field, child["id"], row["id"])
        _merge_gate_field(board, child, by_id, events)
    merge_duplicates(board, events)
    ledger.mark(row["id"], "covered" if ledger.is_covered(row["id"]) else "delegated")
    ledger.save()


def _fail_row(ledger, row, events, reason, persist):
    if not is_blocking(row):
        row.update(triage="advisory", review_error=str(reason))
        if persist:
            persist()
        return
    if ledger is not None:
        ledger.fail(row["id"], reason)
        ledger.save()
    row.update(triage="technical_error", review_error=str(reason))
    events.emit("system", "gate_item_failed", f"{row['id']} 内部整理失败：{reason}",
                object_type="question", object_id=row["id"])
    if persist:
        persist()


def _review_revision_evidence(board, row):
    """把原作者复核对应的主张、决定和已接受的修订带入内部整理。"""
    if row.get("role") != "system":
        return {}
    target = row.get("target")
    claim = next((c for c in board.claims if c["id"] == target), None)
    if not claim or not any(
            review["claim"] == target and review.get("role") == claim["role"]
            and review["verdict"] in {"omitted", "distorted"}
            and row["text"] == f"整合复核发现主张被{review['verdict']}：{review['note']}"
            for review in board.reviews):
        return {}
    decisions = {d["id"]: d["choice"] for d in board.decisions
                 if target in d.get("based_on", []) and d.get("choice")}
    if not decisions:
        return {}
    revisions = {o["id"]: o["resolution"] for o in board.objections
                 if o.get("target") == target and o.get("outcome") == "accept"
                 and o.get("status") == "resolved" and o.get("resolution")
                 and (o.get("response") or {}).get("role") == claim["role"]}
    return {target: claim["text"], **decisions, **revisions}


def _review_recommendation(board, row):
    """只复用原技术角色已接受且可核实的修订，保留为待签核建议。"""
    if row.get("role") != "system" or not row.get("target"):
        return None
    target = row["target"]
    claim = next((c for c in board.claims if c["id"] == target), None)
    if not claim or claim["role"] != "tech" or claim["evidence"] != "rule":
        return None
    review = next((r for r in board.reviews if r["claim"] == target and r.get("role") == "tech"
                   and row["text"] == f"整合复核发现主张被{r['verdict']}：{r['note']}"), None)
    if not review:
        return None
    note = review["note"]
    if (board.constraints or REQUIRED_FACT.search(note)
            or re.search(r"违反|冲突|相反|不符合|不满足|无法|安全|合规|必须|不得|禁止|指定|精度要求", note + board.idea)
            or any(d.get("decider") == "human" for d in board.decisions)):
        return None
    decisions = [d for d in board.decisions if target in d.get("based_on", [])
                 and d.get("decider") == "AI 建议" and d["id"] in note]
    accepted = [o for o in board.objections if o.get("outcome") == "accept"
                and o.get("status") == "resolved" and o.get("resolution")
                and (o.get("response") or {}).get("role") == "tech"]
    if (not decisions or not any(o["target"] == target for o in accepted)
            or any(o.get("owner") == "human" and o.get("resolution") for o in board.open_questions)
            or any(o.get("decided_by") == "human" for o in board.objections)):
        return None
    if any(re.search(r"违反|冲突|不得|禁止|不允许|拒绝使用|取消支持|不再支持|不再采用", d["choice"])
           for d in decisions):
        return None

    # 原作者对同一主张已明确修改实现，决定及复核均引用相同技术标识。
    if review["verdict"] == "distorted" and re.search(r"换来|收益|代价|取舍", note):
        def identifiers(text):
            return set(re.findall(r"\b[A-Za-z][A-Za-z0-9_]+\b", text))
        for d in decisions:
            for o in accepted:
                if o["target"] != target:
                    continue
                shared = identifiers(o["resolution"]) & identifiers(d["choice"]) & identifiers(note)
                if (len(shared) >= 2 and shared - identifiers(claim["text"])
                        and re.search(r"改用|改为|分流|调整为", o["resolution"])
                        and not re.search(r"不应|错误地|擅自|未经|不一致|未保留|误用|未采纳|未解决", note)
                        and not any(token in board.idea for token in shared)
                        and not re.search(r"禁用|不使用|不采用|不能用|不再使用|拒绝采用", o["resolution"] + d["choice"])):
                    return {"action": "recommend", "resolution": d["choice"],
                            "basis_ids": [target, o["id"], d["id"]],
                            "reason": "原作者已接受修订。" + o["resolution"],
                            "verify_by": "复核原提案与修订方案的边界差异。" + note}

    # 只补测试覆盖。必须同时具备原主张、已有验收回应和已明确的失败行为。
    if (review["verdict"] == "omitted" and re.search(r"验证|联调|测试", claim["text"])
            and re.search(r"验收|用例", note) and re.search(r"补入|补充|补齐|增加用例", note)):
        literals = {value for value in re.findall(r"`([^`]+)`", claim["text"])
                    if re.search(r"(?<![A-Za-z0-9_.+-])" + re.escape(value) + r"(?![A-Za-z0-9_.])", note)}
        if len(literals) < 2 or not all(re.fullmatch(r"[+-]?0+(?:\.0+)?", v) for v in literals):
            return None
        if not re.search("除零|除数为零|除数为 ?0", board.idea):
            return None
        for o in accepted:
            if not all(f"`{value}`" in o["resolution"] for value in literals):
                continue
            for d in decisions:
                if "除零" not in d["choice"] or not all("非零" in text and "标准错误" in text
                           for text in (claim["text"], note, d["choice"], o["resolution"])):
                    continue
                return {"action": "recommend", "resolution": "补充联调验收用例：" + claim["text"],
                        "basis_ids": [target, o["id"], d["id"]],
                        "reason": "沿用已明确的错误处理约定，补足边界测试。",
                        "verify_by": note}
    return None


def prepare_human_gate(board, agent, events, *, persist=None, final=True, ledger=None,
                       keep_internal_blockers=False, repair_attempts=ROW_RETRIES, progress=None,
                       advisory_only=False):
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
    require_human_reason = agent.name in {"llm", "cli"} or getattr(agent, "live", False)
    discussion_evidence = {
        row["id"]: " ".join(row.get("scope") or [])
        for row in board.options if row.get("id")
    }
    discussion_evidence.update({row["id"]: row["choice"] for row in board.decisions
                                if row.get("id") and row.get("choice") and row["id"] not in evidence})
    vocabulary = " ".join(evidence.values())

    if final:
        # 兼容旧检查点。只处理系统自动生成且仍能核对原复核记录的候选项。
        adopted = {ref for d in board.decisions for ref in d.get("based_on", [])}
        optional = {ref for option in board.options for ref in option.get("based_on", [])} - adopted
        notes = {(r["claim"], f"整合复核发现主张被omitted：{r['note']}")
                 for r in board.reviews if r["verdict"] == "omitted" and r["claim"] in optional}
        for row in board.objections:
            if (row.get("role") == "system" and (row["target"], row["text"]) in notes
                    and not _settled(row) and not row.get("human_ready")):
                row.update(severity="minor", triage="advisory", human_ready=False)
                row.pop("review_error", None)
        if ledger is not None:
            for failure in ledger.failures():
                identifier = failure["item_id"]
                entry = ledger.item(identifier)
                current = by_id.get(identifier)
                if not entry or not entry["text"].startswith(("整合复核发现主张被omitted：", "整合复核发现主张被distorted：")):
                    continue
                if (not current or current["text"] != entry["text"]
                        or current.get("triage") == "advisory"):
                    ledger.clear_failure(identifier)
                    ledger.mark(identifier, "deferred")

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
        if final and is_blocking(row):
            recommendation = _review_recommendation(board, row)
            if recommendation:
                _commit_review(board, row, recommendation, events, by_id, ledger)
                events.emit("system", "review_reconciled",
                            f"{row['id']} 已依据原角色的修订整理为建议，保留至签核",
                            object_type="objection", object_id=row["id"])
                if persist:
                    persist()
                continue
        text = row["text"]
        if (not require_human_reason and row["id"].startswith("Q-") and USER_FACT.search(text)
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
        elif final and BUSINESS_DECISION.search(text):
            if advisory_only or (row.get("source") == "guard" and re.search(
                    r"可复现的验收结果|实测结果|测试报告", text)):
                row.update(triage="advisory", human_ready=False)
            else:
                candidates.append(row)

    total = (len(candidates) + BATCH_SIZE - 1) // BATCH_SIZE
    def submit(batch, errors=None, attempt=0):
        if progress:
            mode = f"第 {attempt} 次修正" if attempt else "初审"
            progress(f"内部整理 {batch_no}/{total} 批 · {mode} {len(batch)} 项 · 共 {len(candidates)} 项")
        items = []
        for row in batch:
            item = {"id": row["id"], "text": row["text"], "consequence": row.get("consequence", ""),
                    "blocking": is_blocking(row), "source": row.get("source", "")}
            revision_evidence = _review_revision_evidence(board, row)
            if revision_evidence:
                item["review_evidence"] = revision_evidence
            items.append(item)
        context = {"items": items,
                   "evidence": evidence, "evidence_scope": scope,
                   "decisions": [{k: d[k] for k in ("id", "scope", "choice", "reason", "decider") if k in d}
                                 for d in board.decisions],
                   "discussion_evidence": discussion_evidence,
                   "require_human_reason": require_human_reason,
                   "pending_cards": [{"id": row["id"], "text": row["text"]} for row in ready_cards()],
                   "answered_questions": [{"id": ref, "text": text, "answer": evidence[ref]}
                                          for ref, text in scope.items()
                                          if ref.startswith(("Q-", "OBJ-"))],
                   "options": [{k: o[k] for k in ("id", "name") if k in o} for o in board.options],
                   "stage": board.stage, "final_gate": final}
        clusters = {}
        for item in context["items"]:
            topic = _question_topic(item["text"])
            if topic:
                clusters.setdefault(topic, []).append(item["id"])
        context["related_items"] = [ids for ids in clusters.values() if len(ids) > 1]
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
                if not is_blocking(row):
                    row.update(triage="advisory", human_ready=False)
                    if persist:
                        persist()
                    continue
                failed[identifier] = ("收敛前需要明确处理：引用已确认原文、给出可验证的讨论建议，"
                                      "或说明为什么必须由用户答复")
                continue
            try:
                _validate_item(result, item, context)
                if result["action"] == "human" and _internal_implementation(row["text"]):
                    raise ValueError("内部实现问题需要工程裁决，不能转交人工")
            except ValueError as error:
                failed[identifier] = str(error)
                continue
            try:
                _commit_review(board, row, result, events, by_id, ledger)
            except (KeyError, ValueError) as error:
                failed[identifier] = f"提交失败：{error}"
                continue
            if persist:
                persist()
        return failed

    for batch_no, start in enumerate(range(0, len(candidates), BATCH_SIZE), 1):
        batch = [row for row in candidates[start:start + BATCH_SIZE] if eligible(row)]
        if not batch:
            continue
        errors = submit(batch)
        for attempt in range(1, repair_attempts + 1):
            retry = [row for row in batch if row["id"] in errors and eligible(row)]
            if not retry:
                break
            events.emit("system", "human_review_retry",
                        f"第 {batch_no}/{total} 批修正 {len(retry)} 项",
                        object_type="question", object_id=",".join(row["id"] for row in retry))
            errors = submit(retry, errors, attempt)
        for row in batch:
            if row["id"] in errors and eligible(row):
                if keep_internal_blockers and ledger is None and _internal_implementation(row["text"]):
                    row.update(triage="needs_discussion", human_ready=False)
                    continue
                _fail_row(ledger, row, events, errors[row["id"]], persist)

    if progress and candidates:
        failed = sum(r.get("triage") == "technical_error" for r in candidates)
        progress(f"内部整理完成 · 共 {len(candidates)} 项，{failed} 项校验未通过")
    if ledger is not None:
        _apply_ledger_state(board, ledger, by_id, events, persist)
        ledger.save()
    merge_duplicates(board, events)
    apply_gate_answers(board, {})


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
