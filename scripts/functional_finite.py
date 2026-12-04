"""Finite-value batch check, executed in a separate process.

Called by functional_check.py so a hanging evaluate() cannot block the runner.
Writes a JSON result to stdout; exit code 0 only when every planned expression
was executed and every result was finite.
"""

import argparse
import importlib.util
import json
import math
import sys
from pathlib import Path


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法加载：{path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--checker", required=True, help="生成器模块路径")
    parser.add_argument("--generator-function", default="make_cases")
    parser.add_argument("--target-function", default="evaluate")
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--seed", type=int, required=True)
    args = parser.parse_args(argv)

    target = Path(args.target).resolve()
    generator = load_module(Path(args.checker).resolve(), "functional_generator")
    cases = getattr(generator, args.generator_function)(args.count, args.seed)
    sys.path.insert(0, str(target.parent))
    try:
        module = load_module(target, "functional_target")
    except SystemExit as exc:
        print(json.dumps({"planned": len(cases), "executed": 0, "failures": [],
                          "error": str(exc)}, ensure_ascii=False), file=sys.stdout)
        return 2
    if not hasattr(module, "evaluate"):
        print(json.dumps({"planned": len(cases), "executed": 0, "failures": [],
                          "error": "缺少 evaluate(expression)"}, ensure_ascii=False), file=sys.stdout)
        return 2

    executed = 0
    failures = []
    for index, (expression, _expected) in enumerate(cases, 1):
        executed += 1
        try:
            value = float(getattr(module, args.target_function)(expression))
        except Exception as exc:  # noqa: BLE001 - 任何异常都算失败
            failures.append({"index": index, "expression": expression,
                             "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if not math.isfinite(value):
            failures.append({"index": index, "expression": expression,
                             "reason": f"非有限值 {value!r}"})
    print(json.dumps({"planned": len(cases), "executed": executed,
                      "failures": failures[:20]}, ensure_ascii=False))
    return 0 if not failures and executed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
