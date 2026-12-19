"""执行映射预期必须按完整值比较，不能因包含关系把 5 当成 15。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH) not in sys.path:
    sys.path.insert(0, str(ORCH))

import workbench_tacc  # noqa: E402


class ExpectedPrecisionTest(unittest.TestCase):
    def test_expected_15_does_not_accept_5(self):
        acceptance = [{
            "id": "ACC-01", "requirement_id": "R-01",
            "input": "输入 7 和 8", "expected": "输出 15",
            "category_applicability": {"normal": "required"},
        }]
        profile = {"modules": {"M-01": {"unit_tests": [{
            "acc": ["ACC-01"], "call": "add(7, 8)", "expect": "5",
        }]}}}
        with self.assertRaises(ValueError) as caught:
            workbench_tacc._validate_profile_unit_tests(acceptance, profile)
        self.assertIn("不一致", str(caught.exception))
        profile["modules"]["M-01"]["unit_tests"][0]["expect"] = "15"
        workbench_tacc._validate_profile_unit_tests(acceptance, profile)

    def test_multword_chinese_and_structured_expected_are_preserved(self):
        quoted = workbench_tacc._acceptance_expected_checks('输出 "hello world"')
        self.assertEqual(quoted["stdout"]["token"], "hello world")
        self.assertFalse(quoted["stdout"]["contains"])
        chinese = workbench_tacc._acceptance_expected_checks("输出「计算完成」")
        self.assertEqual(chinese["stdout"]["token"], "计算完成")
        spec = {
            "app_type": "cli",
            "acceptance": [{
                "id": "ACC-01", "requirement_id": "R-01",
                "input": "输入 hello", "expected": '输出 "hello world"',
                "required_categories": ["normal"],
                "category_applicability": {"normal": "required"},
            }],
        }
        cases = workbench_tacc.canonical_cli_external_cases(spec, "main.py")
        self.assertEqual(cases[0]["expected"]["stdout"], "hello world")

    def test_missing_execution_mapping_is_rejected_not_guessed(self):
        spec = {
            "app_type": "cli",
            "acceptance": [{
                "id": "ACC-01", "requirement_id": "R-01",
                "input": "按一下按钮", "expected": "体验良好",
                "required_categories": ["normal"],
                "category_applicability": {"normal": "required"},
            }],
        }
        with self.assertRaises(ValueError):
            workbench_tacc.canonical_cli_external_cases(spec, "main.py")


if __name__ == "__main__":
    unittest.main()
