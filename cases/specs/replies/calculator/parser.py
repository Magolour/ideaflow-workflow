"""四则运算表达式的词法分析：把输入切分成数字与运算符 token。

这是离线回放夹具里的“模型回复”，不是交付工程的源码位置；
交付工程由 `build_project.py` 按骨架契约重新落盘，本文件只作为可审查的录屏输入。
"""

from __future__ import annotations

import re

_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([()+\-*/]))")
_OPERATORS = {"+", "-", "*", "/"}
_UNARY_CONTEXT = {"+", "-", "*", "/", "("}


def tokenize(expression: str) -> list[str]:
    """把表达式切成 token 列表；非法字符、悬空运算符抛 ValueError。"""
    if not isinstance(expression, str):
        raise TypeError("expression must be str")
    text = expression.strip()
    if not text:
        raise ValueError("invalid expression")
    tokens: list[str] = []
    position = 0
    while position < len(text):
        match = _TOKEN.match(text, position)
        if not match:
            raise ValueError("invalid expression")
        number, operator = match.groups()
        if number is not None:
            tokens.append(number)
        elif operator == "(":
            tokens.append(operator)
        elif operator == ")":
            if not tokens or tokens[-1] in _OPERATORS or tokens[-1] == "(":
                raise ValueError("invalid expression")
            tokens.append(operator)
        else:
            if not tokens or tokens[-1] in _UNARY_CONTEXT:
                following = _TOKEN.match(text, match.end())
                if operator == "-" and following and following.group(1) is not None:
                    tokens.append("-" + following.group(1))
                    position = following.end()
                    continue
                if operator == "+" and following and following.group(1) is not None:
                    tokens.append(following.group(1))
                    position = following.end()
                    continue
                raise ValueError("invalid expression")
            tokens.append(operator)
        position = match.end()
    if tokens[-1] in _OPERATORS or tokens[-1] == "(":
        raise ValueError("invalid expression")
    return tokens
