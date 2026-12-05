"""四则运算核心：只使用 Python 标准库。"""
from __future__ import annotations

import re

_PATTERN = re.compile(
    r"^\s*(-?\d+(?:\.\d+)?)\s*([+\-*/])\s*(-?\d+(?:\.\d+)?)\s*$")


def evaluate(expression: str) -> float:
    """计算一个只含一个 +、-、* 或 / 的四则运算表达式。"""
    match = _PATTERN.match(str(expression))
    if not match:
        raise ValueError("invalid expression")
    left, operator, right = match.groups()
    a, b = float(left), float(right)
    if operator == "+":
        return a + b
    if operator == "-":
        return a - b
    if operator == "*":
        return a * b
    if b == 0:
        raise ZeroDivisionError("division by zero")
    return a / b


def format_result(value: float) -> str:
    """整数结果不带小数点；其他结果保留四位小数。"""
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.4f}"
