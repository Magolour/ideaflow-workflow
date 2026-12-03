"""Run unittest and write machine-readable discovery/execution evidence.

Usage:
    python scripts/ci_unittest.py <result.json> discover -s tests -t . [-p test*.py] [-v]
    python scripts/ci_unittest.py <result.json> tests.test_foo tests.test_bar

Exit code is non-zero when nothing was discovered, discovery failed, any test
failed/skipped, or expected failures occurred. CI must not rely on stdout alone.
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def parse_discover(args):
    options = {"-s": "tests", "-p": "test*.py", "-t": None}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-v", "-q"}:
            index += 1
            continue
        if arg in options:
            if index + 1 >= len(args):
                raise ValueError(f"{arg} 缺少参数")
            options[arg] = args[index + 1]
            index += 2
            continue
        raise ValueError(f"未知或不支持的 discover 参数：{arg}")
    return options


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2:
        print("usage: ci_unittest.py <result.json> <discover ...|test.name ...>", file=sys.stderr)
        return 2
    output = Path(argv[0])
    args = argv[1:]
    report = {
        "discovered": [],
        "executed": [],
        "tests": 0,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "expected_failures": 0,
        "unexpected_successes": 0,
        "loader_errors": [],
        "problems": [],
    }
    exit_code = 1
    try:
        loader = unittest.TestLoader()
        if args[0] == "discover":
            options = parse_discover(args[1:])
            suite = loader.discover(options["-s"], pattern=options["-p"],
                                    top_level_dir=options["-t"])
        else:
            sys.path.insert(0, str(ROOT))
            suite = loader.loadTestsFromNames(args)

        discovered = [test.id() for test in flatten(suite)]
        executed = []

        class Result(unittest.TextTestResult):
            def startTest(self, test):
                executed.append(test.id())
                super().startTest(test)

        result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
        report.update(
            discovered=discovered,
            executed=executed,
            tests=result.testsRun,
            failures=len(result.failures),
            errors=len(result.errors),
            skipped=len(result.skipped),
            expected_failures=len(result.expectedFailures),
            unexpected_successes=len(result.unexpectedSuccesses),
            loader_errors=[str(item) for item in loader.errors],
            problems=[
                {"test": test.id(), "kind": kind, "reason": str(reason)}
                for kind, entries in (
                    ("failure", result.failures),
                    ("error", result.errors),
                    ("skipped", result.skipped),
                    ("expected_failure", result.expectedFailures),
                    ("unexpected_success", result.unexpectedSuccesses),
                )
                for test, reason in entries
            ],
        )
        clean = (
            result.wasSuccessful()
            and not result.skipped
            and not result.expectedFailures
            and not result.unexpectedSuccesses
            and not loader.errors
            and bool(discovered)
        )
        exit_code = 0 if clean else 1
    except Exception as exc:  # noqa: BLE001 - discovery crash must still leave evidence
        report["loader_errors"].append(f"{type(exc).__name__}: {exc}")
        exit_code = 2
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
