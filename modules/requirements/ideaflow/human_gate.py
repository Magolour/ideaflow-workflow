"""整理待答条目，校验依据，逐项提交人工入口。"""
from __future__ import annotations

import os
import re
import unicodedata
from copy import deepcopy

from .blackboard import _question_key, _question_topic
from .contracts import ContractError, normalize_question
from .gate_ledger import is_question_bookkeeping, unmapped_clauses
from .roles import role_card
from .storage import now_iso
from .call_progress import call_with_progress
from .triage import _card_key, is_blocking, link_duplicate, merge_duplicates


TECHNICAL = re.compile(r"(?<![A-Za-z0-9_])(?:argv|stdin|stdout|stderr|shell|CI|argparse|API|SDK)(?![A-Za-z0-9_])|"
                       r"操作数|运算符|数据结构|退出码|命令行|表达式|数据库|线程|协议|\w+\.py\b", re.I)
INTERNAL = re.compile(r"`|(?<!\w)--[a-z][\w-]*|(?a:(?<!\w)[a-z_]\w*\([^)]*\))", re.I)
OPTION_TEMPLATE = re.compile(r"最小范围|完整范围|待定|终端用户|非技术用户")
USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|目标用户|使用者|客户|使用场景")
BATCH_SIZE = 12
ROW_RETRIES = 2
FINAL_REPAIR = ("最终门（final_gate=true）对 OBJ- 和 Q- 均禁止 discuss。"
                "resolved 须逐字引用能完整回答原题的一句或多句原文，用；分隔，每条依据至少摘录一句。"
                "惯例与整合遗漏先用 converged，须提供相关依据、理由和验证方式。"
                "只有用户独有事实或实质业务取舍才用 human，给出 1–3 道业务确认题，fields 与 questions 一一对应。"
                "仅纯内部实现可用 engineering，须给出相关依据、具体取舍和理由。"
                "涉及对外行为、运算符范围或错误提示时不得用 engineering，请改用 resolved、converged 或 human。")
MULTIPLE_PARTS = re.compile(r"[，,；;？?].+|(?:以及|并且|同时|分别|并).+(?:什么|如何|是否|多少|哪|怎样)")
ENGINEERING_REPAIR = ('本题涉及对外行为或功能范围，严禁再次使用 action="engineering"；'
                      '请用 resolved 引用答复、converged 收敛通用惯例，或 human 确认实质业务取舍。')
SCOPE_MARKERS = re.compile(r"不(?:得|允许|支持|应|能)|禁止|仅|除外|首版|上线后|提前|逾期|失败|成功|离线|在线")
SUBJECT_END = re.compile(r"是否|应该|应当|需要|如何|怎样|怎么|(?:应|要)?(?:保留|采用|使用|支持|选择)|[，,；;？?]")
IMPLEMENTATION = re.compile(r"内部实现|数据结构|索引实现|数据库索引|缓存实现|线程模型|模块拆分|代码组织")
EXTERNAL_BEHAVIOR = re.compile(
    r"业务|用户|输入|输出|格式|提示|退出码|功能范围|验收|时限|延迟|隐私|权限|安全|兼容|运行环境|保留时长"
)
INTERNAL_REVIEW = re.compile(r"整合复核|采[纳用]清单|主张被(?:omitted|distorted)|复核失真|gate_children|basis_ids", re.I)


class _ExternalEngineering(ValueError):
    pass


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


def _field_error(text, vocabulary, *, option=False):
    if not isinstance(text, str) or not 2 <= len(text.strip()) <= 160:
        return '须为 2–160 字的文本'
    if INTERNAL_REVIEW.search(text):
        return '内部复核信息须在讨论中修订，不能作为人工题干或选项'
    allowed = {match.group().casefold() for match in TECHNICAL.finditer(vocabulary)}
    hits = INTERNAL.findall(text)
    hits.extend(word for word in TECHNICAL.findall(text) if word.casefold() not in allowed)
    if option:
        hits.extend(OPTION_TEMPLATE.findall(text))
    return '禁止出现：' + '、'.join(dict.fromkeys(hits)) if hits else ''


def plain_field_question(text, vocabulary=""):
    return not _field_error(text, vocabulary)


def _terms(text):
    value = re.sub(r"是否|什么|如何|怎么|请问|还是|应该|应当|需要|多少|哪里|什么样|明确|必须", " ", text.casefold())
    terms = set(re.findall(r"[a-z][a-z0-9_]+", value))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", value):
        terms.update(phrase[i:i + 2] for i in range(len(phrase) - 1))
    return terms


def _discussion_context(board, items, *, limit):
    """保留明确引用，再按每道题与主张、决定的词语重合度选取讨论上下文。"""
    rows = {
        **{row["id"]: row["text"] for row in board.claims},
        **{row["id"]: row["choice"] for row in board.decisions},
    }
    item_texts = [" ".join(str(item.get(key) or "") for key in
                           ("text", "original", "consequence", "target", "integrity_claim")) for item in items]
    references = set(re.findall(r"(?<![A-Za-z0-9_])(?:CLM|DEC)-\d+", " ".join(item_texts)))
    selected = {identifier for identifier in references if identifier in rows}
    search_terms = {identifier: _terms(text) for identifier, text in rows.items()}
    for row in board.decisions:
        search_terms[row["id"]].update(_terms(row.get("scope") or ""))
        if row["id"] in references:
            selected.update(ref for ref in row.get("based_on", []) if ref in rows)
    rankings = []
    for text in item_texts:
        terms = _terms(text)
        ranked = sorted(rows, key=lambda identifier: -len(terms & search_terms[identifier]))
        rankings.append([identifier for identifier in ranked if terms & search_terms[identifier]])
    # 每题先取最近的一条，避免某个长议题挤掉同批的小议题。
    for rank in range(limit):
        if len(selected) >= limit:
            break
        for ranked in rankings:
            if rank < len(ranked) and len(selected) < limit:
                selected.add(ranked[rank])
    if not selected:
        # 语义改写没有词语重合时，给模型少量背景。修订时会扩大范围。
        selected.update(list(rows)[:min(2, limit)])
    return {
        "discussion_evidence": {identifier: text for identifier, text in rows.items() if identifier in selected},
        "decisions": [{key: row[key] for key in ("id", "scope", "choice", "decider") if key in row}
                      for row in board.decisions if row["id"] in selected],
    }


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


def _opposite_conditions(left, right):
    for positive, negative in OPPOSITE_CONDITIONS:
        if ((positive in left and negative not in left and negative in right and positive not in right)
                or (negative in left and positive not in left and positive in right and negative not in right)):
            return True
    return False


def _question_form(text):
    value = re.sub(r"^(?:请问,?\s*)?(?:(?:你|您)希望)?", "", _question_key(text))
    return value.replace("是否需要支持", "支持")


def _input_modes(text):
    single = re.search(r"命令行参数|(?:单次|每次|一次)(?:只)?(?:计算|输入|处理)(?:一条|一个)", text)
    continuous = re.search(r"交互式(?:连续)?输入|连续输入|多轮输入", text)
    return bool(single and continuous and re.search(r"还是|或者|两者|二者", text))


def _merge_compatible(question, target):
    """校验模型提出的 merge 归并：允许长讨论原句归并到精炼主卡片，拦截对立条件与不同实体误合并。"""
    left, right = _question_form(question), _question_form(target)
    if re.findall(r"\d+(?:\.\d+)?", left) != re.findall(r"\d+(?:\.\d+)?", right):
        return False
    if bool(re.search(r"不得|禁止|不能|仅允许|必须", left)) != bool(re.search(r"不得|禁止|不能|仅允许|必须", right)):
        return False
    if _opposite_conditions(left, right):
        return False
    left_key, right_key = _card_key(left), _card_key(right)
    if left_key == right_key:
        return True
    counts = r'(?:连续)?[一二两三四五六七八九十百千]+次'
    if re.findall(counts, left_key) != re.findall(counts, right_key):
        return False
    if '输入格式示例' in left and '输入格式示例' in right:
        if ('修正建议' in left_key) != ('修正建议' in right_key):
            return False
    if _equivalent(question, target):
        return True
    if _input_modes(left) and _input_modes(right):
        subjects = [re.split(r"(?:预期)?支持|命令行参数|单次|每次|一次", text, 1)[0] for text in (left, right)]
        return subjects[0] == subjects[1] and set(SCOPE_MARKERS.findall(left)) == set(SCOPE_MARKERS.findall(right))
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
    left, right = _question_form(question), _question_form(target)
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
    parts = [part.strip() for part in
             re.split(r"[，,；;](?!\s*(?:还是|或者|或是|或))", str(text or "")) if part.strip()]
    if len(parts) < 2:
        return False
    return sum(1 for part in parts if QUESTION_PART.search(part)) >= 2


def _canonical_decision(text):
    """只做形式归一化；是否等价由类型化决策决定，不靠词义相似度。"""
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = re.sub(r"^(?:按(?:明确)?要求|必须|应当|应该)", "", value.strip())
    return re.sub(r"[\s，。；;、,.:：()（）\[\]【】!?？]+", "", value)


def _related_answer(question, heading, answer):
    if _opposite_conditions(question, heading):
        return False
    if _equivalent(question, heading):
        return True
    question = question.replace("除以零", "除零")
    basis = (heading + " " + answer).replace("除以零", "除零")
    if ("运算" in heading and re.search(r"仅|只|限于", answer)
            and re.search(r"\d\s*[-+*/%^]|\b(?:sqrt|pow|sin|cos|log)\(", question)):
        question = question.replace("表达式", "数学运算")
        basis = basis.replace("运算", "数学运算")
    topical = re.sub(r"你希望|您希望|工具|首版|支持|用户|确认|本次|期间", " ", question)
    return _relevant(question, basis) and bool(_terms(topical) & _terms(basis))


REFERENCE_ONLY = re.compile(r'(?:分别)?(?:识别|区分)?上述([一二三四五六七八九])种情况[。.]?')


def _confirms_enumeration(heading, answer, resolution):
    reference = REFERENCE_ONLY.fullmatch(answer.strip())
    parts = re.split(r'[：:]', heading.rstrip('？?'))
    if not reference or len(parts) != 2 or not re.match(r'^(?:分别)?(?:区分|识别)', resolution):
        return False
    expected = re.split(r'、|或|及', parts[1])
    quoted = re.sub(r'^(?:分别)?(?:区分|识别)', '', re.split(r'[，,。]', resolution)[0])
    actual = re.split(r'、|或|及', quoted.replace('语法或格式错误', '输入格式错误'))
    return len(expected) == '零一二三四五六七八九'.index(reference[1]) and sorted(expected) == sorted(actual)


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
    if (not statements or "" in statements or re.search(r"[？?]", resolution)
            or REFERENCE_ONLY.fullmatch(resolution.strip())):
        raise ValueError('裁决须使用已确认的陈述句。resolution 禁止包含问号（？或 ?）或原题。'
                         '引用已答题时只逐字摘录 answered_questions[].answer；若仅有“上述四种情况”等指代，'
                         '请改引内容完整的答复并更新 basis_ids，否则改用 human')
    question = item["text"]
    if len(clauses) > 1 and not _relevant(question, resolution):
        raise ValueError("裁决须使用能回答原问题的已确认原文")
    scope = context.get("evidence_scope", {})
    quotes = set(clauses)
    matched = set()
    targets = [question]
    if len(basis) > 1 and len(clauses) > 1:
        targets.extend(re.split(r"[，,；;？?]", question))
    for ref in basis:
        contribution = quotes.intersection(_clauses(evidence[ref]))
        excerpt = '；'.join(contribution)
        if ref.startswith(("Q-", "OBJ-")):
            related = (ref in scope and not _opposite_conditions(question, scope[ref])
                       and any(_related_answer(target, scope[ref], excerpt) for target in targets if target))
        else:
            if len(basis) == len(clauses) == 1 and statements <= _source_statements(evidence[ref]):
                contribution = quotes
                excerpt = evidence[ref]
            related = (ref == "IDEA" and len(basis) == 1 or any(
                _relevant(target, scope.get(ref, "") + " " + excerpt) for target in targets))
        if not contribution or not related:
            raise ValueError("裁决须使用能回答原问题的已确认原文")
        matched.update(contribution)
    if matched != quotes:
        raise ValueError("裁决须使用能回答原问题的已确认原文")
    human_basis = [ref for ref in basis if ref.startswith(("Q-", "OBJ-"))]
    conflict_statements = {statement for clause in clauses for statement in _conflict_statements(clause, question)}
    alternatives = list(clauses)
    for ref, value in evidence.items():
        if ref not in basis and (not human_basis or ref not in scope):
            alternatives.append(value)
    for ref, heading in scope.items():
        if ref not in evidence or ref in basis:
            continue
        same_topic = any(other in scope and _equivalent(heading, scope[other]) for other in basis)
        if not same_topic and not _relevant(item["text"], heading):
            continue
        if not human_basis or REFERENCE_ONLY.fullmatch(evidence[ref].strip()):
            other_statements = _source_statements(evidence[ref])
            if not statements <= other_statements and not _confirms_enumeration(heading, evidence[ref], resolution):
                raise ValueError("裁决与已有人工决定不一致")
        else:
            for statement in conflict_statements:
                _check_conflicts(statement, item, [evidence[ref]], same_topic=same_topic)
    for statement in conflict_statements:
        _check_conflicts(statement, item, alternatives)
    return resolution.strip()


def _polarity(text):
    if re.search(r"不(?:得|允许|受?支持|应|能|纳入)|禁止|拒绝|^否$", text):
        return -1
    if re.search(r"允许|支持|纳入|^是$", text):
        return 1
    return 0


def _conflict_terms(text):
    return _terms(re.sub(r'是否|首版|不受?支持|支持|不?允许|不?纳入|禁止|拒绝', ' ', text.split('如', 1)[0]))


def _conflict_statements(text, question, statement=''):
    lines = [line for line in _clauses(text) if not re.search(r'[？?]', line)]
    parts = [_canonical_decision(part) for line in lines for part in re.split(r'[，,]', line)
             if _polarity(part.strip()) or re.search(r'\d', part)]
    if len(parts) >= 2:
        for target in (question, statement):
            terms = _conflict_terms(target)
            scores = [len(terms & _conflict_terms(part)) for part in parts]
            best = max(scores)
            if best:
                return {part for part, score in zip(parts, scores) if score == best}
    return _source_statements(text)


def _check_conflicts(statement, item, alternatives, *, same_topic=False):
    numbers = re.findall(r"\d+(?:\.\d+)?", statement.split("如", 1)[0])
    candidates = {part for text in alternatives for part in _conflict_statements(text, item['text'], statement)}
    for alternative in candidates:
        if alternative == statement:
            continue
        if not same_topic and (len(_terms(alternative) & _terms(statement)) < 2
                               or not _relevant(item["text"], alternative)):
            continue
        other_numbers = re.findall(r"\d+(?:\.\d+)?", alternative.split("如", 1)[0])
        if (numbers and other_numbers and numbers != other_numbers
                or _polarity(alternative) * _polarity(statement) == -1):
            raise ValueError("已确认依据之间可能冲突")


def _validate_item(row, item, context):
    action = row.get("action")
    if action == "converged":
        category = row.get("category")
        basis = row.get("basis_ids")
        choice = row.get("resolution")
        discussion = context.get("discussion_evidence", {})
        evidence = {**context["evidence"], **discussion}
        if (category not in {"convention", "integrity"}
                or not isinstance(choice, str) or not choice.strip()
                or re.search(r"[？?]|待定|待确认|按假设|看情况", choice)
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or not isinstance(row.get("verification"), str) or not row["verification"].strip()
                or not isinstance(basis, list) or not basis
                or any(not isinstance(ref, str) or ref not in evidence for ref in basis)
                or not any(_relevant(discussion.get(item.get("integrity_claim"), item["text"]), evidence[ref])
                           for ref in basis)):
            raise ValueError("讨论结论须有分类、相关依据、具体决定、理由和验证方式")
        if category == "integrity":
            if not item.get("integrity_claim") or item["integrity_claim"] not in basis:
                raise ValueError("整合修订须引用原主张并补入具体内容")
            if INTERNAL_REVIEW.search(choice) or not _relevant(discussion.get(item["integrity_claim"], ""), choice):
                raise ValueError("须补入原主张的实质内容，不能只声称已修复清单")
        elif (USER_FACT.search(item["text"]) or INTERNAL_REVIEW.search(item["text"])
              or not _relevant(item["text"], choice)):
            raise ValueError("惯例收敛不能代填用户事实或处理内部诊断")
        _check_conflicts(_canonical_decision(choice), item, context["evidence"].values())
    elif action == "resolved":
        _resolution(row, item, context)
    elif action == "engineering":
        basis, choice, reason = row.get("basis_ids"), row.get("resolution"), row.get("reason")
        evidence = context["evidence"]
        if (not isinstance(choice, str) or not choice.strip() or EXTERNAL_BEHAVIOR.search(choice)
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
        if not _internal_implementation(item["text"]):
            if EXTERNAL_BEHAVIOR.search(item["text"]) or '运算符' in item["text"]:
                raise _ExternalEngineering("工程裁决只处理纯内部实现")
            raise ValueError("工程裁决只处理纯内部实现")
    elif action == "merge":
        target = next((card for card in context.get("pending_cards", [])
                       if card["id"] == row.get("target_id")), None)
        if not target or target["id"] == item["id"] or not _merge_compatible(item["text"], target["text"]):
            raise ValueError("须指向内容等价的已有待答卡片")
    elif action == "human":
        if item.get("integrity_claim") or INTERNAL_REVIEW.search(item["text"]):
            raise ValueError("内部复核遗漏须用 converged 修订方案，不能转交人工")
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
            detail = _field_error(text, vocabulary)
            if detail:
                raise ValueError(f'人工题干必须是不含内部实现细节的业务问题（{detail}）')
            question["text"] = text
            options = question.get("options", [])
            if not isinstance(options, list):
                raise ValueError('选项须为列表')
            errors = [f'选项{index}：{error}' for index, option in enumerate(options, 1)
                      if (error := _field_error(option, vocabulary, option=True))]
            if errors:
                raise ValueError('选项不得包含内部术语或空泛范围模板（' + '；'.join(errors) + '）')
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
    if action in {"resolved", "engineering", "converged"}:
        engineering = action == "engineering"
        owner = "system:architecture" if engineering else "system:discussion"
        row.update(resolution=result["resolution"].strip(),
                   resolution_basis_ids=list(result["basis_ids"]), owner=owner, triage="resolved")
        if row["id"].startswith("OBJ-"):
            row.update(status="resolved", outcome="discussion", decided_by=owner)
        reason = "依据：" + ", ".join(result["basis_ids"])
        if engineering or action == "converged":
            reason += "。取舍：" + result["reason"].strip()
        if action == "converged":
            reason += "。验证：" + result["verification"].strip()
            row["verification"] = result["verification"].strip()
        board.add_decision(scope=f"{'工程' if engineering else '讨论'}裁决 {row['id']}",
                           choice=row["resolution"], reason=reason, decider=owner,
                           based_on=[ref for ref in result["basis_ids"] if ref.startswith("CLM-")])
        if ledger is not None:
            ledger.set_fields(row["id"], [{"key": "decision", "text": row["text"],
                                           "impact": str(result.get("impact") or "")}])
            ledger.cover(row["id"], "decision",
                         kind="discussion" if action == "converged" else "engineering" if engineering else "evidence",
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
    return re.sub(r"^\s*(?:[\[【]?\b(?:Q|OBJ|CLM|DEC)-\d+\b[\]】]?(?:\s*[:：、.\-]\s*|\s+))+",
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
            owner = str(row.get("owner") or row.get("decided_by") or "human")
            if owner.startswith("system:"):
                request.update(status="resolved", answer=row["resolution"], actor=owner, answered_at=now_iso())
                ledger.cover(request["item_id"], request["field_key"], kind="discussion",
                             value=row["resolution"], ref=request["id"], actor=owner)
            else:
                ledger.answer(request["id"], row["resolution"], actor=owner)
            changed = True
        except (KeyError, ValueError):
            continue
    for item_id, row in rows.items():
        entry = ledger.item(item_id) or {}
        for field in entry.get("fields", []):
            request = ledger.request(field.get("child_id"))
            if not field.get("coverage") and request and request["status"] == "resolved":
                ledger.cover(item_id, field["key"], kind="human", value=request["answer"],
                             ref=request["id"], actor=request["actor"])
                changed = True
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
    if not field.get("child_id"):
        form = _question_form(field["text"])
        matches = [row for row in board.open_questions if row.get("source") == "gate"
                   and row.get("parent_id") and not row.get("duplicate_of") and not row.get("gate_children")
                   and row is not parent and _question_form(row["text"]) == form]
        child = next((row for row in matches if row.get("resolution") and row.get("owner") == "human"), None)
        if child is None:
            child = next((row for row in matches if row.get("human_ready") and not row.get("resolution")), None)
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
        # 清理旧检查点自动生成的归并备注，保留真正需要答复的同级字段。
        fields = entry.get("fields", [])
        obsolete = [field for field in fields if field.get("fallback") and not field.get("coverage")
                    and is_question_bookkeeping(field["text"])
                    and (ledger.request(field.get("child_id")) or {}).get("status") == "pending"
                    and not (by_id.get(field.get("child_id")) or {}).get("resolution")]
        if obsolete and len(obsolete) < len(fields):
            entry["fields"] = [field for field in fields if field not in obsolete]
            for field in obsolete:
                child_id = field["child_id"]
                request = ledger.request(child_id)
                request["status"] = "retired"
                row["gate_children"] = [ref for ref in row.get("gate_children", []) if ref != child_id]
                if child_id in by_id:
                    child = by_id[child_id]
                    child.update(blocking=False, blocking_declared=False, human_ready=False, triage="advisory")
                    child.pop("review_error", None)
                ledger.mark(child_id, "retired")
                events.emit("system", "gate_note_retired", f"{child_id} 是议题归并备注，已移出待答字段",
                            object_type="question", object_id=child_id)
        for field in entry.get("fields", []):
            coverage = field.get("coverage") or {}
            child_id = field.get("child_id")
            request = ledger.request(child_id) or {}
            if (coverage.get("kind") == "human" and child_id and child_id not in by_id
                    and request.get("status") == "resolved" and request.get("item_id") == item_id
                    and request.get("field_key") == field["key"] and request.get("answer") == coverage["value"]):
                child = _ensure_gate_child(board, row, field, by_id)
                board.resolve_question(child["id"], coverage["value"], owner="human")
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
    gaps = unmapped_clauses(row["text"], [" ".join([field["text"], *field["options"]]) for field in fields])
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


def _tolerant_gate() -> bool:
    """IDEAFLOW_GATE_TOLERANT=1 时，整理失败的阻断项降级为待定假设而非整轮失败。"""
    return os.environ.get("IDEAFLOW_GATE_TOLERANT", "").strip().lower() in {"1", "true", "yes", "on"}


def _fail_row(ledger, row, events, reason, persist):
    if not is_blocking(row) or _tolerant_gate():
        if ledger is not None:
            ledger.mark(row["id"], "deferred")
            ledger.save()
        row.update(blocking=False, human_ready=False, triage="technical_deferred",
                   review_error=str(reason))
        if row["id"].startswith("OBJ-"):
            row["severity"] = "major"
        events.emit("system", "gate_item_deferred",
                    f"{row['id']} 未通过内部复核，降级为待定假设：{reason}",
                    object_type="question", object_id=row["id"])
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


def prepare_human_gate(board, agent, events, *, persist=None, final=True, ledger=None, progress=None):
    """收敛前给每个未裁决的阻断项安排可答的人工入口。

    模型只提出候选拆解；程序用账本判断“必需字段是否都有覆盖”。
    整理失败的条目单独记为技术故障，不伪装成业务卡，也不挡住同批已通过的决定。
    """
    by_id = {row["id"]: row for row in board.open_questions + board.objections}
    for row in by_id.values():
        if not row.get("resolution"):
            row["text"] = _clean_question(row)
    merge_duplicates(board, events)

    blocking_rows = [row for row in by_id.values() if is_blocking(row) and not _settled(row)]
    if ledger is not None:
        ledger.sync_items(blocking_rows)
        ledger.save()
        _apply_ledger_state(board, ledger, by_id, events, persist)
        gate_cover_from_answers(board, ledger)

    evidence, scope = _review_evidence(board)
    vocabulary = " ".join(evidence.values())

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

    external_rejections = {}

    def delegate_original(row):
        if INTERNAL_REVIEW.search(row["text"]) or row.get("integrity_claim"):
            _fail_row(ledger, row, events, "内部复核未完成修订，禁止生成兜底人工题", persist)
            return
        fallback = {"action": "human", "questions": [{"text": row["text"], "impact": "模型未能拆解为字段"}]}
        _commit_review(board, row, fallback, events, by_id, ledger)
        if persist:
            persist()

    def submit(batch, errors=None):
        def split_batch():
            middle = len(batch) // 2
            failed = {}
            for half in (batch[:middle], batch[middle:]):
                active = [row for row in half if eligible(row)]
                if active:
                    hints = {row["id"]: errors[row["id"]] for row in active} if errors else None
                    failed.update(submit(active, hints))
            return failed

        context = {"items": [{"id": row["id"], "text": row["text"],
                              "integrity_claim": row.get("integrity_claim"),
                              "consequence": row.get("consequence", "")} for row in batch],
                   "evidence": evidence, "evidence_scope": scope,
                   **_discussion_context(board, batch, limit=32 if errors else 16),
                   "discussion_policy": "先在讨论中收敛通用惯例、安全底线及整合遗漏。converged 必须说明理由和验证；"
                                        "不得用惯例编造用户事实、改变已确认约束或替用户选择存在实质业务取舍的范围。",
                   "pending_cards": [{"id": row["id"], "text": row["text"]} for row in ready_cards()],
                   "answered_questions": [{"id": ref, "text": text, "answer": evidence[ref]}
                                          for ref, text in scope.items()
                                          if ref.startswith(("Q-", "OBJ-"))],
                   "options": [{key: option[key] for key in ("id", "name", "scope")
                                if key in option} for option in board.options],
                   "stage": board.stage, "final_gate": final}
        if errors:
            context["repair_errors"] = errors
        try:
            label = f"问题收敛：{len(batch)} 项（{batch[0]['id']} 起）" + (" · 修订重试" if errors else "")
            raw = call_with_progress(lambda: agent.respond("human_review", role_card("tech"), deepcopy(context)),
                                     progress, label)
        except Exception as error:
            # 输出结构失败可以拆批修复。超时或连接失败时，递归拆批会连续触发更多慢调用。
            if (isinstance(error, ContractError) and len(batch) > 1
                    and error.code not in {"CLI_TIMEOUT", "CLI_START_FAILED", "CLI_CLEANUP_FAILED",
                                           "CLI_CANCELLED", "LLM_UNAVAILABLE"}):
                return split_batch()
            reason = f"模型调用失败：{type(error).__name__}: {error}"
            if progress:
                progress(f"问题收敛：{reason}；本批记录为内部处理失败")
            for row in batch:
                _fail_row(ledger, row, events, reason, persist)
            return {}
        results = _review_rows(raw, {row["id"] for row in batch})
        if not results:
            bulk_preview = ledger is None and len(candidates) > BATCH_SIZE
            if len(batch) > 1 and not (bulk_preview and raw == {"items": []}):
                return split_batch()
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
                delegate_original(row)
                continue
            try:
                _validate_item(result, item, context)
            except ValueError as error:
                if action == "merge" and "内容等价" in str(error):
                    failed[identifier] = f"{error}。请改用 human，为原问题提供独立题干和 2–6 个合适选项。"
                    continue
                failed[identifier] = str(error)
                if action == "engineering":
                    failed[identifier] = ENGINEERING_REPAIR + str(error)
                    if isinstance(error, _ExternalEngineering):
                        external_rejections[identifier] = external_rejections.get(identifier, 0) + 1
                if final and action in ("resolved", "engineering"):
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
        if progress:
            progress(f"问题收敛：第 {start // BATCH_SIZE + 1}/{(len(candidates) + BATCH_SIZE - 1) // BATCH_SIZE} 批，"
                     f"共 {len(candidates)} 项待整理")
        errors = submit(batch)
        for _ in range(ROW_RETRIES):
            retry = [row for row in batch if row["id"] in errors and eligible(row)]
            if not retry:
                break
            errors = submit(retry, errors)
        for row in batch:
            if row["id"] in errors and eligible(row):
                if (final and row["id"].startswith("Q-")
                        and external_rejections.get(row["id"]) == ROW_RETRIES + 1):
                    delegate_original(row)
                    continue
                _fail_row(ledger, row, events, errors[row["id"]], persist)

        if progress:
            remaining = sum(eligible(row) for row in candidates)
            progress(f"问题收敛：本批整理结束，剩余 {remaining} 项待完成内部处理")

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
