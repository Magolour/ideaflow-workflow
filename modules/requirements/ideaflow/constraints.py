"""从约束文本里抽取可计算的边界：期限、人力、禁止事项。

自审查（覆盖／冲突／验收）依赖这三个抽取器，因此单独成模块，
避免把解析规则散落在草案生成与审查逻辑里。
"""

from __future__ import annotations

import re

_NUMBER = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_DEADLINE = re.compile(r"(\d+|[一二两三四五六七八九十]+)\s*(天|日|周|星期|个月|月)")
_HEADCOUNT = re.compile(r"(\d+|[一二两三四五六七八九十]+)\s*(?:名|个|位)?\s*(?:开发|工程师|人)")
_FORBIDDEN = re.compile(
    r"(?:不(?:默认)?(?:接入|引入|支持|采用|使用|实现|提供|包含|允许|做|接|把|将)|禁止|禁用|不得|排除|拒绝|拦截|非目标)"
    r"[\s:：]*([^\s，,。；;！!？?\n]{2,}(?:、[^\s，,。；;！!？?\n]{2,})*(?:\s+[^\s，,。；;！!？?\n]{2,})?)"
)
_LIMITED_DEPENDENCY = re.compile(
    r"(?:(?:仅|只|只能|仅能|仅限|限定|只允许|仅允许|只使用|仅使用|只用|仅用|仅依赖|只依赖|"
    r"只能使用|必须使用|限定使用)[^，,。；;！!？?\n]{0,30}?"
    r"(?:标准库|零依赖|无第三方|不依赖第三方|无外部依赖|不依赖外部))"
    r"|(?:(?:不|禁止|禁用|不得|不能|不允许|无需|不依赖|不使用|不引入)"
    r"[^，。；;！!？?\n]{0,16}?(?:第三方(?:依赖|库|软件包|包|模块)?|外部依赖|外部库))"
)
_THIRD_PARTY_TECH = re.compile(
    r"(?<![A-Za-z0-9_])(flask|django|fastapi|tornado|bottle|aiohttp|requests|httpx|"
    r"sqlalchemy|pydantic|numpy|pandas|scipy|pytest|click|typer|rich|jinja2|celery|"
    r"redis|pymongo|psycopg2?|mysqlclient|uvicorn|gunicorn|starlette|werkzeug|"
    r"pyramid|sanic|quart|falcon|openai|langchain|torch|tensorflow|keras|"
    r"flask-restful|flask_sqlalchemy)(?![A-Za-z0-9_])", re.I)
_NEGATED_TECH_PREFIX = re.compile(
    r"(?:不使用|不采用|不引入|不依赖|不接|不用|未使用|未采用|未引入|无|没有|无需|不需要|"
    r"禁止|禁用|不得|排除|拒绝|拦截|非目标|移除|删除|去除|去掉|反对|避免|免于)"
    r"[^，。；;！!？?\n]{0,16}$", re.I)
_NEGATED_TECH_SUFFIX = re.compile(
    r"^[^，。；;！!？?\n]{0,12}(?:被拒绝|被禁止|被排除|禁用|禁止|排除|拒绝|不适用|未采用|"
    r"未使用|不使用|不需要|不可用|已移除|移除|删除)", re.I)
_GENERIC_TOPIC = re.compile(
    r"未确认前|已确认|未确认|确认前|确认后|不默认|默认采用|自动过期|超期|"
    r"系统|功能|支持|使用|实现|接入|引入|采用"
)


def to_int(token: str) -> int | None:
    if token.isdigit():
        return int(token)
    if token in _NUMBER:
        return _NUMBER[token]
    # 十一、二十这类简单组合
    if "十" in token:
        left, _, right = token.partition("十")
        tens = _NUMBER.get(left, 1) if left else 1
        ones = _NUMBER.get(right, 0) if right else 0
        return tens * 10 + ones
    return None


def deadline_days(text: str) -> int | None:
    """把“两周”“14 天”“1 个月”换算成天；没有期限信息返回 None。"""
    match = _DEADLINE.search(text)
    if not match:
        return None
    amount = to_int(match.group(1))
    if amount is None:
        return None
    unit = match.group(2)
    if unit in ("周", "星期"):
        return amount * 7
    if unit in ("个月", "月"):
        return amount * 30
    return amount


def replace_deadline(text: str, days: int) -> str:
    """替换期限片段，保留同一条约束里的其余内容。"""
    return _DEADLINE.sub(f"{days} 天", text, count=1)


def headcount(text: str) -> int | None:
    """“只有两名开发”“2 人” → 2。"""
    match = _HEADCOUNT.search(text)
    if not match:
        return None
    return to_int(match.group(1))


_LEADING_SUPPORT = re.compile(
    r"^(?:(?:提供|支持|实现|使用|接入|引入|采用|包含|允许|启用|新增|开放|保留|读取|做|接)+)")
_TRAILING_GENERIC = re.compile(r"(?:功能|能力|模块|服务|系统)$")
# 排除项以具体动作开头时（删除图书/接入支付），动作与对象必须同时命中；
# 只命中对象不能证明候选方案做了被禁止的动作。
CONCRETE_ACTIONS = (
    "删除", "清除", "移除", "清空", "重置", "添加", "修改", "编辑", "更新",
    "查询", "搜索", "导出", "导入", "上传", "下载", "保存", "持久化", "连接",
    "调用", "依赖", "访问", "注册", "登录", "通知", "分享", "评论", "发布",
    "购买", "下单", "结算", "统计", "推荐", "创建", "审批", "支付",
)
_ACTION_SYNONYMS = {
    "删除": ("删除", "移除", "清除", "清空"),
    "修改": ("修改", "编辑", "更新"),
    "查询": ("查询", "搜索", "检索"),
    "保存": ("保存", "存储", "持久化"),
}


def _clean_subject(subject: str) -> str:
    text = re.sub(r"（.*$", "", str(subject or "")).strip()
    text = _GENERIC_TOPIC.sub("", text).strip()
    text = _LEADING_SUPPORT.sub("", text).strip()
    shortened = _TRAILING_GENERIC.sub("", text).strip()
    return text if len(shortened) == 1 else shortened


def forbidden_subjects(text: str) -> list[str]:
    """抽取被明确排除的东西：不做在线支付 → 在线支付；仅用标准库 → 第三方依赖。"""
    subjects = (_clean_subject(part) for match in _FORBIDDEN.findall(text)
                for part in match.split("、"))
    result = [subject for subject in subjects if len(subject) >= 2]
    if _LIMITED_DEPENDENCY.search(str(text or "")):
        result.append("第三方依赖")
    return list(dict.fromkeys(result))


def dependency_limited_subject(text: str) -> bool:
    """该约束是否在结构上限定了技术依赖（例如仅标准库/不使用第三方/禁用某框架）。"""
    return (any("第三方" in subject or "外部依赖" in subject or "依赖库" in subject
                for subject in forbidden_subjects(text))
            or bool(_THIRD_PARTY_TECH.search(str(text or ""))))


def _external_imports(text: str) -> bool:
    stdlib = getattr(__import__("sys"), "stdlib_module_names", set())
    for match in re.finditer(r"\b(?:import|from)\s+([A-Za-z_][\w]*)", str(text or "")):
        module = match.group(1)
        if module in {"__future__"}:
            continue
        if stdlib and module not in stdlib:
            return True
    return bool(re.search(r"\bpip\s+install\b|requirements\.txt", str(text or ""), re.I))


def introduces_third_party_dependency(text: str) -> bool:
    """判断文本是否引入第三方框架/库；否定或历史说明不算。"""
    value = str(text or "")
    if not value:
        return False
    if _external_imports(value):
        return True
    # 按分句处理，避免“不使用 Flask，改用标准库”里的否定被其他分句吞掉。
    for clause in _CLAUSE.split(value):
        for match in _THIRD_PARTY_TECH.finditer(clause):
            prefix = clause[:match.start()]
            suffix = clause[match.end():]
            if _NEGATED_TECH_PREFIX.search(prefix) or _NEGATED_TECH_SUFFIX.search(suffix):
                continue
            return True
    return False


_TRAILING_ACTIONS = ("删除", "修改", "编辑", "添加", "创建", "更新", "移除",
                     "导出", "导入", "查询", "搜索")


def split_exclusion(subject: str) -> tuple[str, str]:
    """把排除项拆成 (动作, 对象)；没有动作时动作返回空串。"""
    clean = _clean_subject(subject)
    for action in sorted(CONCRETE_ACTIONS, key=len, reverse=True):
        if clean.startswith(action):
            return action, clean[len(action):].strip("的之 ")
    for action in sorted(_TRAILING_ACTIONS, key=len, reverse=True):
        if clean.endswith(action) and len(clean) > len(action):
            return action, clean[:-len(action)].strip("的之 ")
    return "", clean


def _action_present(action: str, clause: str) -> bool | None:
    synonyms = _ACTION_SYNONYMS.get(action, (action,))
    positions = [clause.find(word) for word in synonyms if word in clause]
    if not positions:
        return None
    start = min(positions)
    prefix = clause[:start]
    if re.search(r"不(?:拒绝|禁止|排除|拦截|限制)\s*$", prefix.strip()):
        return True
    if re.search(r"(?:不|未|无|没有|禁止|不得|免|无需|不需要|不(?:再)?(?:提供|支持|实现|"
                 r"使用|引入|采用|包含|允许|启用|新增|开放|保留|读取|做))", prefix):
        return False
    suffix = clause[start:]
    if re.search(r"(?:被拒绝|被禁止|被排除|不可用|不允许|禁止|关闭|已移除)", suffix):
        return False
    return True


def _gram_hit(gram: str, candidate: str) -> bool:
    if not gram:
        return False
    if gram.isascii() and gram.isalnum():
        # ASCII 片段按完整 token 边界匹配，避免 location 的 "tion"
        # 命中 platform/preconditions 这类无关单词内部。
        return bool(re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(gram)}(?![A-Za-z0-9_])", candidate))
    return gram in candidate


def shares_topic(left: str, right: str, *, window: int = 2) -> bool:
    """粗略判断两段文字是否在说同一件事。

    长主题（≥6 字）要求 3 字连续重叠，避免“跨校区自提调度”与“自提点”
    因共享“自提”被误判；短主题（如“在线支付”）仍用 2 字，保留“支付”这类判断。
    最终是否算冲突仍由人工问题兜底。
    """
    if not left or not right:
        return False
    # 技术标识符按完整 token 比较，避免 stdin 命中 stdout。
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", left.strip()):
        return bool(re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(left.strip())}(?![A-Za-z0-9_])",
            right))
    literal = _GENERIC_TOPIC.sub("", left).strip()
    if len(literal) >= 2 and literal in _GENERIC_TOPIC.sub("", right):
        return True
    if 4 <= len(left) < 6:
        # 4-5 字短主题忽略泛化词（访问/计数/数据等）的 2 字重叠，
        # 避免“计数持久化”仅因“计数”命中“点击计数”而被误判。
        right_text = _GENERIC_TOPIC.sub("", right)
        gram_slice = 2
        for index in range(len(left) - gram_slice + 1):
            gram = left[index:index + gram_slice]
            if gram in _GENERIC_OVERLAP:
                continue
            if _gram_hit(gram, right_text):
                return True
        return False
    size = 4 if len(left) >= 6 else window
    right_parts = _GENERIC_TOPIC.split(right)
    for part in _GENERIC_TOPIC.split(left):
        for index in range(len(part) - size + 1):
            gram = part[index:index + size]
            if gram in _GENERIC_OVERLAP:
                continue
            if gram.isalnum() and any(_gram_hit(gram, candidate)
                                      for candidate in right_parts):
                return True
    return False


NEGATIONS = ("不做", "不支持", "禁止", "不引入", "不接", "改为线下", "不使用",
             "无需", "不需", "不需要", "不必", "免于", "不涉及", "不包含", "不允许",
             "禁用", "不得", "不实现", "不提供", "不采用", "不默认", "排除", "拒绝", "拦截",
             "报错", "非目标", "返回错误", "不读取", "不依赖", "不持久化", "无额外", "没有", "无",
             "不把", "不将", "不在", "不另设", "不单独", "不额外", "不含",
             "避免", "防止", "杜绝", "消除", "保持单一", "保持唯一",
             "不设", "不各设", "不各", "无任何", "没有任何", "不含任何",
             "不启用", "不开启", "不额外设", "未采纳", "未采用", "未使用",
             "不纳入", "暂不")
_GENERIC_OVERLAP = {"访问", "使用", "支持", "实现", "提供", "显示", "处理", "操作",
                    "功能", "系统", "服务", "输入", "输出", "数据", "内容", "页面",
                    "计数", "校验", "提示", "管理", "记录"}
_ACTION = r"支持(?!被|属于|为非目标)|提供|实现|引入|接入|采用|使用|包含|允许|启用|新增|开放|保留|读取"
_CLAUSE = re.compile(r"[，,。；;！？\n]|但是?|然而|不过|而是|同时|并且|并对|并为|并在|却|反而")
# 将“不允许使用”“无需支持”等视为一个谓词，避免内部动词重置否定。
_PREDICATE = re.compile(
    rf"不(?:拒绝|拦截|排除|禁止|报错)|(?P<negative>(?:{'|'.join(sorted(NEGATIONS, key=len, reverse=True))})"
    rf"(?:\s*(?:{_ACTION}))*)|{_ACTION}"
)


def introduces_subject(subject: str, choice: str) -> bool:
    """逐分句检查，保留顿号并列项，让后置的拒绝语义覆盖整组。"""
    subject = re.sub(r"（.*$", "", str(subject or "")).strip()
    if not subject:
        return False
    action, obj = split_exclusion(subject)
    if action:
        for clause in _CLAUSE.split(choice):
            present = _action_present(action, clause)
            if present is None:
                continue
            if obj and obj not in clause and not shares_topic(obj, clause):
                continue
            if present:
                return True
        return False
    if subject.startswith("把"):
        relation = re.match(r"把(.+?)(?:当作|作为|视为|算作)(.+)", subject)
        if relation:
            target = relation.group(1).strip()
            if target and not shares_topic(target, choice):
                return False
    if (subject in {"第三方依赖", "第三方库", "外部依赖", "外部库"}
            or "第三方" in subject or "标准库" in subject or "依赖库" in subject):
        if introduces_third_party_dependency(choice):
            return True
        subject = "thirdPartyDependency"
        choice = re.sub(r"第三方(?:软件包|依赖|库|包|模块)", f" {subject} ", choice)
        choice = re.sub(r"外部依赖|依赖库", f" {subject} ", choice)
    if subject.startswith(("跨运行", "跨会话", "持久化")):
        for alternative in subject.split("或"):
            pattern = re.escape(alternative).replace("跨运行", "跨(?:运行|会话)(?:保存|保留|存储)?")
            if alternative.startswith("持久化"):
                target = re.escape(alternative[3:])
                pattern = rf"(?:持久化(?:保存|存储)?(?:的)?{target}|{target}持久化|跨(?:运行|会话)(?:保存|保留|存储){target})"
            marked = re.sub(r"(?<!不)" + pattern, " restrictedToken ", choice)
            if marked != choice and introduces_subject("restrictedToken", marked):
                return True
        return False
    for clause in _CLAUSE.split(choice):
        if not shares_topic(subject, clause):
            continue
        # 先看命中项前的动作，再检查“被拒绝”“时报错”等后置判断。
        start = 0
        negative = False
        for predicate in _PREDICATE.finditer(clause):
            part = clause[start:predicate.start()]
            if shares_topic(subject, part):
                # “支持甲不支持乙”中的第二个动作有自己的宾语，不能回溯否定甲。
                tail = clause[predicate.end():].strip()
                postfix = (not tail or tail.startswith(("并", "且", "或", "处理", "提示",
                                                        "记入", "计入", "列入", "归入", "归档",
                                                        "已", "被"))
                           or part.rstrip().endswith(("被", "均", "一律", "时", "为", "属", "属于")))
                if not negative and not (predicate["negative"] and postfix):
                    return True
                if negative and not predicate["negative"] and part.rstrip().endswith("被"):
                    return True
            negative = bool(predicate["negative"])
            start = predicate.end()
        if not negative and shares_topic(subject, clause[start:]):
            return True
    return False


_NEGATION_CUE = re.compile(
    r"不|未|无|没有|禁止|禁用|不得|排除|拒绝|拦截|报错|省略|免于|无需|不需要|非目标|清除")
_POSITIVE_CUE = re.compile(
    r"支持|提供|实现|引入|接入|采用|使用|包含|允许|启用|新增|开放|保留|读取|可用|"
    r"可访问|可操作|可执行|保存|持久化|依赖|调用|访问|连接")
_EMPTY_SUBJECTS = {"功能", "能力", "系统", "服务", "模块"}


def assess_subject(subject: str, choice: str) -> dict[str, str]:
    """对单个排除项给出 明确冲突 / 明确一致 / 无法确定。"""
    clean = re.sub(r"（.*$", "", str(subject or "")).strip()
    if not clean:
        return {"status": "consistent", "evidence": ""}
    if introduces_subject(clean, choice):
        for clause in _CLAUSE.split(choice):
            if introduces_subject(clean, clause):
                return {"status": "conflict", "evidence": clause.strip()}
        return {"status": "conflict", "evidence": str(choice or "").strip()}
    action, obj = split_exclusion(clean)
    for clause in _CLAUSE.split(choice):
        if not clause.strip():
            continue
        topic = obj if (action and obj) else (action or clean)
        if topic and topic in _EMPTY_SUBJECTS:
            continue
        if action:
            if _action_present(action, clause) is None:
                continue
        elif not shares_topic(clean, clause):
            continue
        if _NEGATION_CUE.search(clause):
            continue
        if _POSITIVE_CUE.search(clause):
            return {"status": "uncertain", "evidence": clause.strip()}
        return {"status": "uncertain", "evidence": clause.strip()}
    return {"status": "consistent", "evidence": ""}


def assess_constraint(constraint_text: str, choice: str) -> dict[str, str]:
    """汇总一条约束对候选实现的判断，保留原始约束与证据片段。"""
    subjects = forbidden_subjects(constraint_text)
    if not subjects:
        return {"status": "consistent", "constraint": constraint_text,
                "subject": "", "evidence": ""}
    verdicts = []
    for subject in subjects:
        result = assess_subject(subject, choice)
        verdicts.append((subject, result))
    conflict = next(((s, r) for s, r in verdicts if r["status"] == "conflict"), None)
    if conflict:
        return {"status": "conflict", "constraint": constraint_text,
                "subject": conflict[0], "evidence": conflict[1]["evidence"]}
    uncertain = next(((s, r) for s, r in verdicts if r["status"] == "uncertain"), None)
    if uncertain:
        return {"status": "uncertain", "constraint": constraint_text,
                "subject": uncertain[0], "evidence": uncertain[1]["evidence"]}
    return {"status": "consistent", "constraint": constraint_text,
            "subject": subjects[0], "evidence": ""}
