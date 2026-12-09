"""整理待答条目，校验依据，逐项提交人工入口。"""
from __future__ import annotations

import re
from copy import deepcopy

from .blackboard import _question_key
from .contracts import ContractError
from .roles import role_card
from .triage import is_blocking, merge_duplicates


TECHNICAL = re.compile(r"(?<![A-Za-z0-9_])(?:argv|stdin|stdout|stderr|shell|CI|argparse|API|SDK)(?![A-Za-z0-9_])|"
                       r"操作数|运算符|一元|数据结构|退出码|命令行|表达式|数据库|线程|协议|\w+\.py\b", re.I)
INTERNAL = re.compile(r"\`|(?<!\w)--[a-z][\w-]*|\b[\w-]+\([^)]*\)", re.I)
USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|目标用户|使用者|客户|使用场景")
BATCH_SIZE = 8
ROW_RETRIES = 2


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
    if len(matched) != len(basis):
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
    elif action == "human":
        questions = row.get("questions")
        if not isinstance(questions, list) or not 1 <= len(questions) <= 4:
            raise ValueError("人工问题需按单一业务决定拆分")
        vocabulary = " ".join(context["evidence"].values())
        for question in questions:
            if not isinstance(question, dict) or not plain_question(question.get("text"), vocabulary):
                raise ValueError("人工题干必须是可理解的单一问题")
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


def _commit_review(board, row, result):
    action = result["action"]
    if action == "resolved":
        row.update(resolution=result["resolution"].strip(),
                   resolution_basis_ids=list(result["basis_ids"]),
                   owner="system:discussion", triage="resolved")
        if row["id"].startswith("OBJ-"):
            row.update(status="resolved", outcome="discussion", decided_by="system:discussion")
        board.add_decision(scope=f"讨论裁决 {row['id']}", choice=row["resolution"],
                           reason="依据：" + ", ".join(result["basis_ids"]), decider="system:discussion")
    elif action == "human":
        row.update(gate_children=[], triage="delegated")
        for question in result["questions"]:
            child = board.add_question(question["text"], source="discussion", blocking=is_blocking(row))
            child.update(human_ready=True, parent_id=row["id"], original=row["text"],
                         options=[{"key": chr(65 + i), "text": text}
                                  for i, text in enumerate(question.get("options", []))])
            row["gate_children"].append(child["id"])
    else:
        row["triage"] = "needs_discussion"
        row["reviewed_stage"] = board.stage


def prepare_human_gate(board, agent, events, *, persist=None):
    merge_duplicates(board, events)
    evidence, scope = _review_evidence(board)
    vocabulary = " ".join(evidence.values())
    eligible = []
    for row in board.open_questions + board.unresolved_blocking():
        if (row.get("resolution") or row.get("gate_children") or row.get("human_ready")
                or row.get("duplicate_of") or row.get("triage") == "contract_repair_failed"
                or row.get("reviewed_stage") == board.stage):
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
        eligible.append(row)

    def submit(batch, errors=None):
        context = {"items": [{"id": row["id"], "text": row["text"],
                              "consequence": row.get("consequence", "")} for row in batch],
                   "evidence": evidence, "evidence_scope": scope, "decisions": board.decisions,
                   "options": board.options, "stage": board.stage}
        if errors:
            context["repair_errors"] = errors
        try:
            raw = agent.respond("human_review", role_card("tech"), deepcopy(context))
        except Exception as error:
            return {row["id"]: type(error).__name__ for row in batch}
        rows = _review_rows(raw, {row["id"] for row in batch})
        failed = {}
        for row, item in zip(batch, context["items"]):
            identifier = row["id"]
            result = rows.get(identifier)
            try:
                if result is None:
                    raise ValueError("缺失或重复的评审编号")
                _validate_item(result, item, context)
            except ValueError as error:
                failed[identifier] = str(error)
                continue
            _commit_review(board, row, result)
            events.emit("architect", "human_reviewed", f"{identifier}：{result['action']}",
                        object_type="question", object_id=identifier, version=board.version)
            if persist:
                persist()
        return failed

    for start in range(0, len(eligible), BATCH_SIZE):
        batch = eligible[start:start + BATCH_SIZE]
        failed = submit(batch)
        for row in batch:
            identifier = row["id"]
            if identifier not in failed:
                continue
            errors = {identifier: failed[identifier]}
            for _ in range(ROW_RETRIES):
                errors = submit([row], errors)
                if not errors:
                    break
            if errors:
                row.update(triage="contract_repair_failed", review_error=errors[identifier])
                events.emit("system", "contract_repair_failed", f"{identifier}：{errors[identifier]}",
                            object_type="question", object_id=identifier, version=board.version)
                if persist:
                    persist()
    merge_duplicates(board, events)
    apply_gate_answers(board, {})


def apply_gate_answers(board, answers):
    for row in board.open_questions:
        if (row.get("human_ready") and not row.get("duplicate_of")
                and answers.get(row["id"]) and not row.get("resolution")):
            board.resolve_question(row["id"], answers[row["id"]], owner="human")
            board.add_decision(scope=f"澄清 {row['id']}", choice=answers[row["id"]], reason="人工答复", decider="human")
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
                if row["id"].startswith("OBJ-"):
                    row.update(status="resolved", outcome=canonical.get("outcome") or "system",
                               decided_by=row["owner"])
                changed = True
            elif children and all(child and child.get("resolution") and child.get("owner") in
                                  {"human", "human:assumed"} for child in children):
                resolution = "；".join(f"{child['text']} {child['resolution']}" for child in children)
                owner = ("human" if all(child["owner"] == "human" for child in children)
                         else "human:assumed")
                if row["id"].startswith("OBJ-"):
                    board.resolve_objection(row["id"], resolution, decider=owner)
                else:
                    board.resolve_question(row["id"], resolution, owner=owner)
                board.add_decision(scope=f"人工裁决 {row['id']}", choice=resolution,
                                   reason="拆分问题逐项答复：" + ", ".join(row["gate_children"]), decider=owner)
                changed = True
