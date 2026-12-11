"""四则运算求值：基于词法 token 的递归下降解析，支持优先级与括号。

这是离线回放夹具里的“模型回复”，不是交付工程的源码位置。
"""

from __future__ import annotations

from calccore.parser import tokenize


class _Cursor:
    """顺序读取 token；越界时统一报非法表达式。"""

    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.index = 0

    def peek(self) -> str | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def take(self) -> str:
        token = self.peek()
        if token is None:
            raise ValueError("invalid expression")
        self.index += 1
        return token


def _parse_expression(cursor: _Cursor) -> float:
    value = _parse_term(cursor)
    while cursor.peek() in ("+", "-"):
        operator = cursor.take()
        right = _parse_term(cursor)
        value = value + right if operator == "+" else value - right
    return value


def _parse_term(cursor: _Cursor) -> float:
    value = _parse_factor(cursor)
    while cursor.peek() in ("*", "/"):
        operator = cursor.take()
        right = _parse_factor(cursor)
        if operator == "*":
            value = value * right
        else:
            if right == 0:
                raise ZeroDivisionError("division by zero")
            value = value / right
    return value


def _parse_factor(cursor: _Cursor) -> float:
    token = cursor.take()
    if token == "(":
        value = _parse_expression(cursor)
        if cursor.take() != ")":
            raise ValueError("invalid expression")
        return value
    try:
        return float(token)
    except ValueError:
        raise ValueError("invalid expression") from None


def evaluate(expression: str) -> float:
    """计算四则运算表达式，先乘除后加减并支持括号。"""
    cursor = _Cursor(tokenize(expression))
    value = _parse_expression(cursor)
    if cursor.peek() is not None:
        raise ValueError("invalid expression")
    return value
