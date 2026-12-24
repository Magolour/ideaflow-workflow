"""Machine-readable unittest probe for one or more test IDs.

Run with cwd = target workspace so the workspace's own `tests` package wins.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import unittest
from pathlib import Path


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: unittest_probe.py <result.json> <test.id> ...", file=sys.stderr)
        return 2
    output = Path(argv[0])
    names = argv[1:]
    sys.path.insert(0, os.getcwd())
    payload = {
        "sources": {}, "discovered": [], "executed": [], "failures": [], "errors": [],
        "skipped": [], "subtest_failures": [], "expected_failures": [],
        "unexpected_successes": [], "loader_errors": [], "success": False,
    }
    try:
        suite = unittest.TestLoader().loadTestsFromNames(names)
        payload["discovered"] = [test.id() for test in flatten(suite)]

        class Result(unittest.TextTestResult):
            def startTest(self, test):
                super().startTest(test)
                payload["executed"].append(test.id())
                method = getattr(test, test._testMethodName)
                source = Path(inspect.getfile(inspect.unwrap(method))).resolve()
                payload["sources"][test.id()] = source.relative_to(Path.cwd().resolve()).as_posix()

            def addFailure(self, test, err):
                super().addFailure(test, err)
                payload["failures"].append(test.id())

            def addError(self, test, err):
                super().addError(test, err)
                payload["errors"].append(test.id())

            def addSkip(self, test, reason):
                super().addSkip(test, reason)
                payload["skipped"].append(test.id())

            def addSubTest(self, test, subtest, err):
                super().addSubTest(test, subtest, err)
                if err is not None:
                    payload["subtest_failures"].append(
                        f"{test.id()}::{getattr(subtest, '_subDescription', lambda: '')()}")

            def addExpectedFailure(self, test, err):
                super().addExpectedFailure(test, err)
                payload["expected_failures"].append(test.id())

            def addUnexpectedSuccess(self, test):
                super().addUnexpectedSuccess(test)
                payload["unexpected_successes"].append(test.id())

        runner = unittest.TextTestRunner(stream=open(os.devnull, "w", encoding="utf-8"),
                                         resultclass=Result, verbosity=0)
        runner.run(suite)
        ok = (bool(payload["discovered"])
              and bool(payload["executed"])
              and set(payload["executed"]) == set(payload["discovered"])
              and not payload["failures"]
              and not payload["errors"]
              and not payload["skipped"]
              and not payload["subtest_failures"]
              and not payload["expected_failures"]
              and not payload["unexpected_successes"])
        payload["success"] = ok
    except Exception as error:  # noqa: BLE001 - discovery/import failure must be evidence
        payload["loader_errors"].append(f"{type(error).__name__}: {error}")
        ok = False
    finally:
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
