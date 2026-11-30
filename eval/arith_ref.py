"""四则运算参考实现：单文件、不依赖第三方库，供 300 题基准使用。

用法：
    python eval/arith_ref.py "3 + 4"
    from arith_ref import evaluate
"""
from __future__ import annotations

import re
import sys

_PATTERN = re.compile(
    r"^\s*(-?\d+(?:\.\d+)?)\s*([+\-*/])\s*(-?\d+(?:\.\d+)?)\s*$")


def evaluate(expression: str) -> float:
    match = _PATTERN.match(str(expression))
    if not match:
        raise ValueError("invalid expression")
    left, operator, right = match.groups()
    a, b = float(left), float(right)
    if operator == "+":
        result = a + b
    elif operator == "-":
        result = a - b
    elif operator == "*":
        result = a * b
    else:
        if b == 0:
            raise ZeroDivisionError("division by zero")
        result = a / b
    return result


def format_result(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    return f"{value:.4f}"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("用法：python arith.py \"3 + 4\"", file=sys.stderr)
        return 2
    try:
        print(format_result(evaluate(argv[1])))
    except ZeroDivisionError:
        print("error: division by zero", file=sys.stderr)
        return 1
    except ValueError:
        print("error: invalid expression", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
