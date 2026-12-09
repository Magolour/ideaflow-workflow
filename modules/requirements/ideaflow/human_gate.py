"""整理待答条目，校验依据，逐项提交人工入口。"""
from __future__ import annotations

import re
from copy import deepcopy

from .blackboard import _question_key, _question_topic
from .contracts import ContractError, normalize_question
from .roles import role_card
from .triage import is_blocking, link_duplicate, merge_duplicates


TECHNICAL = re.compile(r"(?<![A-Za-z0-9_])(?:argv|stdin|stdout|stderr|shell|CI|argparse|API|SDK)(?![A-Za-z0-9_])|"
                       r"操作数|运算符|一元|数据结构|退出码|命令行|表达式|数据库|线程|协议|\w+\.py\b", re.I)
INTERNAL = re.compile(r"\`|(?<!\w)--[a-z][\w-]*|\b[\w-]+\([^)]*\)", re.I)
USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|目标用户|使用者|客户|使用场景")
BATCH_SIZE = 12
ROW_RETRIES = 2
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
    return {_question_key(re.sub(r"^(?:按(?:明确)?要求|必须)", "", line.strip()))
            for line in re.split(r"[\n。；;！!]", text) if line.strip() and not re.search(r"[？?]", line)}


def _resolution(row, item, context):
    resolution = row.get("resolution")
    basis = row.get("basis_ids")
    evidence = context["evidence"]
    if (not isinstance(resolution, str) or not resolution.strip()
            or not isinstance(basis, list) or not basis
            or any(not isinstance(ref, str) or ref not in evidence for ref in basis)
            or re.search(r"按最小范围继续|采用最小实现|按假设继续|待确认|待定|可考虑|尚未明确", resolution)):
        raise ValueError("裁决须引用已确认依据")
    statement = _question_key(re.sub(r"^(?:按(?:明确)?要求|必须)", "", resolution.strip()))
    scope = context.get("evidence_scope", {})
    matched = [ref for ref in basis if statement in _source_statements(evidence[ref])
               and _relevant(item["text"], scope.get(ref, "") + " " + evidence[ref])]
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
            if alternative == statement or len(_terms(alternative) & _terms(statement)) < 2:
                continue
            other_numbers = re.findall(r"\d+(?:\.\d+)?", alternative)
            if (numbers and other_numbers and numbers != other_numbers
                    or bool(re.search(r"不(?:得|允许|支持|应|能)|禁止", alternative))
                    != bool(re.search(r"不(?:得|允许|支持|应|能)|禁止", statement))):
                if _relevant(item["text"], alternative):
                    raise ValueError("已确认依据之间可能冲突")
    return resolution.strip()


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
        max_questions = 3 if MULTIPLE_PARTS.search(_question_key(item.get("text", ""))) else 1
        if not isinstance(questions, list) or not 1 <= len(questions) <= max_questions:
            raise ValueError("默认只生成一道人工题，必要时拆成至多三道")
        vocabulary = " ".join(context["evidence"].values())
        for question in questions:
            if not isinstance(question, dict):
                raise ValueError("人工题干必须是结构化对象")
            try:
                text = normalize_question(question, "questions.text")["text"]
            except ContractError as error:
                raise ValueError(error.message) from error
            if not plain_question(text, vocabulary):
                raise ValueError("人工题干必须是可理解的单一问题")
            question["text"] = text
            options = question.get("options", [])
            if not isinstance(options, list) or any(
                    not plain_question(option, vocabulary)
                    or re.search(r"最小范围|完整范围|待定|终端用户|非技术用户", option)
                    for option in options):
                raise ValueError("选项不得包含内部术语或空泛范围模板")
            if options and (not 2 <= len(options) <= 6
                            or len({_question_key(option) for option in options}) != len(options)):
                raise ValueError("选项必须独立且不重复；填写题使用空选项")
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


def _commit_review(board, row, result, events, by_id):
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
    elif action == "merge":
        link_duplicate(row, by_id[result["target_id"]], by_id, board, events)
    elif action == "human":
        row.update(gate_children=[], triage="delegated")
        for question in result["questions"]:
            child = board.add_question(question["text"], source="discussion", blocking=is_blocking(row))
            child.update(human_ready=True, parent_id=row["id"], original=row["text"],
                         options=[{"key": chr(65 + i), "text": text}
                                  for i, text in enumerate(question.get("options", []))])
            by_id[child["id"]] = child
            row["gate_children"].append(child["id"])
        merge_duplicates(board, events)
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


def prepare_human_gate(board, agent, events, *, persist=None, final=True):
    """收敛前给每个未裁决的阻断项安排可答的人工入口。"""
    by_id = {row["id"]: row for row in board.open_questions + board.objections}
    for row in by_id.values():
        if not row.get("resolution"):
            row["text"] = _clean_question(row)
    merge_duplicates(board, events)
    evidence, scope = _review_evidence(board)
    vocabulary = " ".join(evidence.values())

    def ready_cards():
        return [row for row in by_id.values() if row.get("human_ready") and not (
            row.get("resolution") or row.get("duplicate_of") or row.get("gate_children"))]

    def eligible(row):
        return not (row.get("resolution") or row.get("status") == "resolved"
                    or row.get("gate_children") or row.get("human_ready") or row.get("duplicate_of"))

    candidates = []
    for row in by_id.values():
        if not eligible(row) or row.get("triage") == "advisory":
            continue
        text = row["text"]
        if (row["id"].startswith("Q-") and USER_FACT.search(text)
                and plain_question(text, vocabulary) and not re.search(r"还是|或者|或是|是否", text)
                and not any(_terms(text) & _terms(scope.get(ref, "") + " " + value)
                            for ref, value in evidence.items())):
            row.update(triage="needs_human", human_ready=True, options=[])
            if persist:
                persist()
            continue
        if (is_blocking(row) and row.get("triage") != "contract_repair_failed"
                and row.get("reviewed_stage") != board.stage):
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
            return {row["id"]: type(error).__name__ for row in batch}
        results = _review_rows(raw, {row["id"] for row in batch})
        failed = {}
        for row, item in zip(batch, context["items"]):
            if not eligible(row):
                continue
            identifier = row["id"]
            result = results.get(identifier)
            try:
                if result is None:
                    raise ValueError("缺失或重复的评审编号")
                _validate_item(result, item, context)
                if final and result["action"] == "discuss":
                    if _internal_implementation(row["text"]):
                        raise ValueError("收敛前请给出带依据的工程取舍或明确需要外部决定的问题")
                    raise ValueError("最终人工门不能再保留 discuss，请合并到已有待答卡片(merge)、引用依据裁决(resolved)或整理为清晰人工题(human)")
            except ValueError as error:
                failed[identifier] = str(error)
                continue
            _commit_review(board, row, result, events, by_id)
            events.emit("architect", "human_reviewed", f"{identifier}：{result['action']}",
                        object_type="question", object_id=identifier, version=board.version)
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
        for identifier, error in errors.items():
            row = by_id[identifier]
            if not eligible(row):
                continue
            row.update(triage="contract_repair_failed", review_error=error)
            events.emit("system", "contract_repair_failed", f"{identifier}：{error}",
                        object_type="question", object_id=identifier, version=board.version)
            if persist:
                persist()

    if final:
        for row in by_id.values():
            if not eligible(row) or not is_blocking(row):
                continue
            # 只自动归并题干完全相同的卡片。无把握的条目保留其原意并交人工答复。
            canonical = next((card for card in ready_cards()
                              if _question_key(card["text"]) == _question_key(row["text"])
                              and not card.get("options")), None)
            if canonical:
                link_duplicate(row, canonical, by_id, board, events)
            else:
                row.update(triage="needs_human", human_ready=True, options=[], repair_fallback=True)
                if "original" in row:
                    row["original"] = _clean_question({**row, "text": row["original"]})
                events.emit("system", "human_review_fallback", f"{row['id']} 需要人工答复",
                            object_type="question", object_id=row["id"], version=board.version)
            if persist:
                persist()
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
