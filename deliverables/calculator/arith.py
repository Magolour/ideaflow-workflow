"""Python 命令行计算器，同时也是可导入的 evaluate(expression) 模块。"""
from __future__ import annotations

import sys
from pathlib import Path

# 允许 arith_check.py 通过文件路径加载本文件时，仍能找到同目录的 ops.py。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ops import evaluate, format_result  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("error: invalid expression", file=sys.stderr)
        return 1
    try:
        print(format_result(evaluate(args[0])))
    except ZeroDivisionError:
        print("error: division by zero", file=sys.stderr)
        return 1
    except (TypeError, ValueError):
        print("error: invalid expression", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
