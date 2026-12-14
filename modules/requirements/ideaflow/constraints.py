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
    r"(?:不(?:默认)?(?:接入|引入|支持|采用|使用|实现|做|接)|禁止|不得)"
    r"\s*([\w]{2,})"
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
    text = re.sub(r"不做\s*(?=不引入|不使用|不接入|不支持|禁止|不得)", "", text)
    subjects = (_GENERIC_TOPIC.sub("", match).strip() for match in _FORBIDDEN.findall(text))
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
    size = 4 if len(left) >= 6 else window
    right_parts = _GENERIC_TOPIC.split(right)
    for part in _GENERIC_TOPIC.split(left):
        for index in range(len(part) - size + 1):
            gram = part[index:index + size]
            if gram.isalnum() and any(gram in candidate for candidate in right_parts):
                return True
    return False


_ACTION = re.compile(
    r"^(?:(?:本系统|系统|首版|本期|必须|应当|应|只|仅)\s*)*"
    r"(?P<negative>不做\s+(?=不|禁止|不得)|不得|禁止|无需|不\s*)?"
    r"(?:再)?(?:引入|接入|支持|采用|使用|实现|提供|启用|做)?\s*(?P<subject>.+)$"
)


def scope_rule(text: str) -> dict[str, str] | None:
    """从一个明确的范围条款提取方向与对象。整句保留，避免按共享字符判冲突。"""
    clean = re.sub(r"^(?:人工裁决|范围|约束|要求)\s*[:：]\s*", "", text.strip())
    clean = clean.strip(" 。；;！!？?")
    # 旧导出给已经是否定的条款再加了展示前缀，不是逻辑上的双重取反。
    clean = re.sub(r"^(?:不做\s*)+(?=不|禁止|不得|无需)", "", clean)
    if not clean or re.search(r"[，,；;。！？?]|是否|不默认|默认不", clean):
        return None
    match = _ACTION.fullmatch(clean)
    if not match:
        return None
    subject = re.sub(r"\s+", "", match["subject"]).casefold()
    if len(subject) < 2:
        return None
    return {"polarity": "negative" if match["negative"] else "positive", "subject": subject}


def constraint_rules(text: str) -> list[dict[str, str]]:
    return [rule for part in re.split(r"[。；;，,]", text) if (rule := scope_rule(part))]
