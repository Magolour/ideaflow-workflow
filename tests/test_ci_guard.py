"""CI 分组防假绿的回归断言（成员 6）。

判定逻辑只认 ci_unittest.py 的机器结果：零用例、漏跑、重复执行、漏套件、
失败、跳过、预期失败、发现错误、非零退出都必须判红。

运行：python -m unittest tests.test_ci_guard -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ci_guard  # noqa: E402

GROUP = ci_guard.Group(
    name="demo",
    cwd=ROOT,
    args=("discover", "-s", "tests", "-t", "."),
    min_tests=3,
    expect_suites=("test_demo", "test_other"),
)

IDS = [
    "tests.test_demo.DemoTest.test_a",
    "tests.test_demo.DemoTest.test_b",
    "tests.test_other.OtherTest.test_c",
]


def payload(**overrides) -> dict:
    data = {
        "discovered": list(IDS),
        "executed": list(IDS),
        "tests": len(IDS),
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "expected_failures": 0,
        "unexpected_successes": 0,
        "loader_errors": [],
        "problems": [],
    }
    data.update(overrides)
    return data


class EvaluateMachineTest(unittest.TestCase):
    def verdict(self, data: dict, returncode: int = 0) -> list[str]:
        return ci_guard.evaluate_machine(GROUP, data, returncode)

    def test_clean_result_passes(self):
        self.assertEqual([], self.verdict(payload()))

    def test_zero_tests_is_rejected(self):
        issues = self.verdict(payload(discovered=[], executed=[], tests=0))
        self.assertTrue(any("零用例" in issue for issue in issues), issues)

    def test_count_below_baseline_is_rejected(self):
        data = payload()
        data["tests"] = 2
        issues = self.verdict(data)
        self.assertTrue(any("用例数下降" in issue for issue in issues), issues)

    def test_not_executed_is_rejected(self):
        data = payload()
        data["executed"] = IDS[:2]
        data["tests"] = 2
        issues = self.verdict(data)
        self.assertTrue(any("漏跑" in issue for issue in issues), issues)

    def test_duplicate_execution_is_rejected(self):
        data = payload()
        data["executed"] = [IDS[0], IDS[0], IDS[1]]
        issues = self.verdict(data)
        self.assertTrue(any("重复执行" in issue for issue in issues), issues)

    def test_missing_suite_is_rejected(self):
        data = payload()
        data["discovered"] = data["executed"] = [IDS[0], IDS[1]]
        data["tests"] = 2
        issues = self.verdict(data)
        self.assertTrue(any("漏收集" in issue for issue in issues), issues)

    def test_failures_and_skips_are_rejected(self):
        for key in ("failures", "errors", "skipped", "expected_failures", "unexpected_successes"):
            with self.subTest(key=key):
                issues = self.verdict(payload(**{key: 1}))
                self.assertTrue(any(key in issue for issue in issues), issues)

    def test_loader_errors_are_rejected(self):
        issues = self.verdict(payload(loader_errors=["ImportError: boom"]))
        self.assertTrue(any("发现错误" in issue for issue in issues), issues)

    def test_nonzero_exit_is_rejected(self):
        issues = self.verdict(payload(), returncode=1)
        self.assertTrue(any("非零退出码" in issue for issue in issues), issues)


class RealRunTest(unittest.TestCase):
    def test_group_runs_and_writes_machine_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "demo_test.py").write_text(
                "import unittest\n\n"
                "class DemoTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8")
            group = ci_guard.Group(
                name="demo-real",
                cwd=project,
                args=("discover", "-s", ".", "-p", "demo_test.py"),
                min_tests=1,
                expect_suites=("demo_test",),
            )
            original_log_dir = ci_guard.LOG_DIR
            ci_guard.LOG_DIR = project / "logs"
            try:
                result = ci_guard.run_group(group)
                self.assertEqual("passed", result["status"], result)
                self.assertEqual(1, result["tests"])
                self.assertTrue((ci_guard.LOG_DIR / "demo-real.txt").is_file())
            finally:
                ci_guard.LOG_DIR = original_log_dir


if __name__ == "__main__":
    unittest.main()
