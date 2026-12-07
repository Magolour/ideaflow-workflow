"""300 道四则运算题的生成与校验，供执行器采集证据使用。

用法：
    python eval/arith_check.py --target eval/arith_ref.py --count 300
    python eval/arith_check.py --target output/code/arith.py --seed 20261130

退出码：全部通过为 0，任一失败为 1；加载不到目标程序为 2。
"""
from __future__ import annotations

import argparse
import importlib.util
import math
import random
import sys
from pathlib import Path

OPS = ("+", "-", "*", "/")
TOLERANCE = 1e-6


def load_target(path: Path):
    if not path.is_file():
        raise SystemExit(f"找不到目标程序：{path}")
    spec = importlib.util.spec_from_file_location("arith_target", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法加载目标程序：{path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as error:  # noqa: BLE001 - 加载失败统一报出
        raise SystemExit(f"目标程序导入失败：{error}")
    if not hasattr(module, "evaluate"):
        raise SystemExit("目标程序缺少 evaluate(expression) 函数")
    return module


def decimal_text(rng: random.Random, value: float) -> str:
    return f"{value:.{rng.choice((1, 2))}f}"


def make_cases(count: int, seed: int) -> list[tuple[str, float]]:
    rng = random.Random(seed)
    cases: list[tuple[str, float]] = []
    while len(cases) < count:
        operator = rng.choice(OPS)
        if rng.random() < 0.6:
            left = float(rng.randint(0, 99))
            right = float(rng.randint(0, 99))
        else:
            left = float(decimal_text(rng, rng.uniform(0, 99)))
            right = float(decimal_text(rng, rng.uniform(0, 99)))
        if operator == "/":
            if right == 0:
                continue
            expected = left / right
        elif operator == "+":
            expected = left + right
        elif operator == "-":
            expected = left - right
        else:
            expected = left * right
        expression = f"{left:g} {operator} {right:g}"
        cases.append((expression, expected))
    return cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="300 道四则运算题的生成与校验")
    parser.add_argument("--target", required=True, help="被校验的程序路径")
    parser.add_argument("--count", type=int, default=300, help="题目数量，默认 300")
    parser.add_argument("--seed", type=int, default=20261130, help="随机种子，保证可复现")
    args = parser.parse_args(argv)

    if args.count < 1:
        parser.error("--count must be positive")
    module = load_target(Path(args.target))
    cases = make_cases(args.count, args.seed)
    failures = []
    for index, (expression, expected) in enumerate(cases, 1):
        try:
            actual = float(module.evaluate(expression))
        except Exception as error:  # noqa: BLE001 - 任何异常都算失败
            failures.append((index, expression, expected, f"{type(error).__name__}: {error}"))
            continue
        if not math.isfinite(actual) or abs(actual - expected) > TOLERANCE:
            failures.append((index, expression, expected, actual))

    if failures:
        for index, expression, expected, actual in failures[:10]:
            print(f"#{index} {expression} 期望 {expected:g} 实际 {actual}")
        print(f"{args.count - len(failures)}/{args.count} passed")
        return 1
    print(f"{args.count}/{args.count} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
