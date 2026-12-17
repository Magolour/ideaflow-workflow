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
    r"(?:不(?:默认)?(?:接入|引入|支持|采用|使用|实现|提供|包含|允许|做|接)|禁止|禁用|不得|排除|拒绝|拦截|非目标)"
    r"[\s:：]*(\w{2,}(?:、\w{2,})*)"
)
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


def forbidden_subjects(text: str) -> list[str]:
    """抽取被明确排除的东西：不做在线支付 → 在线支付。"""
    subjects = (_GENERIC_TOPIC.sub("", part).strip() for match in _FORBIDDEN.findall(text)
                for part in match.split("、"))
    return list(dict.fromkeys(subject for subject in subjects if len(subject) >= 2))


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
    size = 4 if len(left) >= 6 else window
    right_parts = _GENERIC_TOPIC.split(right)
    for part in _GENERIC_TOPIC.split(left):
        for index in range(len(part) - size + 1):
            gram = part[index:index + size]
            if gram.isalnum() and any(gram in candidate for candidate in right_parts):
                return True
    return False


NEGATIONS = ("不做", "不支持", "禁止", "不引入", "不接", "改为线下", "不使用",
             "无需", "不需", "不需要", "不必", "免于", "不涉及", "不包含", "不允许",
             "禁用", "不得", "不实现", "不提供", "不采用", "不默认", "排除", "拒绝", "拦截",
             "报错", "非目标", "返回错误", "不读取", "不依赖", "不持久化", "无额外", "没有", "无")
_ACTION = r"支持(?!被|属于|为非目标)|提供|实现|引入|接入|采用|使用|包含|允许|启用|新增|开放|保留|读取"
_CLAUSE = re.compile(r"[，,。；;！？\n]|但是?|然而|不过|而是|同时|并且|并对|并为|并在|却|反而")
# 将“不允许使用”“无需支持”等视为一个谓词，避免内部动词重置否定。
_PREDICATE = re.compile(
    rf"不(?:拒绝|拦截|排除|禁止|报错)|(?P<negative>(?:{'|'.join(sorted(NEGATIONS, key=len, reverse=True))})"
    rf"(?:\s*(?:{_ACTION}))*)|{_ACTION}"
)


def introduces_subject(subject: str, choice: str) -> bool:
    """逐分句检查，保留顿号并列项，让后置的拒绝语义覆盖整组。"""
    if subject in {"第三方依赖", "第三方库"}:
        subject = "thirdPartyDependency"
        choice = re.sub(r"第三方(?:软件包|依赖|库|包|模块)", f" {subject} ", choice)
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
                postfix = (not tail or tail.startswith(("并", "且", "或", "处理", "提示"))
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
