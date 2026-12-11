"""把文本切分成小写单词（非计算器试跑样例的模型回复夹具）。"""

from __future__ import annotations

import re

_WORD = re.compile(r"[A-Za-z0-9_']+")


def split_words(text: str) -> list[str]:
    """按字母/数字切词并转小写；非字符串输入抛 TypeError。"""
    if not isinstance(text, str):
        raise TypeError("text must be str")
    return [match.group(0).lower() for match in _WORD.finditer(text)]
