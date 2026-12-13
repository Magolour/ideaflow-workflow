"""IdeaFlow Calculator 命令行入口（由 IdeaFlow 阶段 3 自动装配生成，请勿手改）。

主入口只做参数解析、上游模块编排与错误到退出码的映射；业务逻辑都在兄弟模块里。
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calccore.parser import tokenize  # noqa: E402
from calccore.ops import evaluate  # noqa: E402
from calccore.formatting import format_result  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print('error: invalid expression', file=sys.stderr)
        return 1
    expression = args[0]
    try:
        tokenize(expression)
        result = evaluate(expression)
        print(format_result(result))
    except ZeroDivisionError:
        print('error: division by zero', file=sys.stderr)
        return 1
    except ValueError:
        print('error: invalid expression', file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
