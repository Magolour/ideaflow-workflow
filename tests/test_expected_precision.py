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

    def test_chinese_expected_with_embedded_digits_matches_exact_text(self):
        acceptance = [{
            "id": "ACC-09", "requirement_id": "R-08",
            "input": "输入 101",
            "expected": "提示成绩须为0至100的数值，数据不保存",
            "category_applicability": {"error": "required"},
        }]
        profile = {"modules": {"M-05": {"unit_tests": [{
            "acc": ["ACC-09"], "call": "validate_score(101)",
            "expect": "提示成绩须为0至100的数值，数据不保存",
        }]}}}
        workbench_tacc._validate_profile_unit_tests(acceptance, profile)

        # Leading/trailing digit boundaries must still prevent '5 分' matching '15 分'.
        boundary_acc = [{
            "id": "ACC-02", "requirement_id": "R-01",
            "input": "输入 7 和 8", "expected": "输出 15 分",
            "category_applicability": {"normal": "required"},
        }]
        bad_profile = {"modules": {"M-01": {"unit_tests": [{
            "acc": ["ACC-02"], "call": "add(7, 8)", "expect": "5 分",
        }]}}}
        with self.assertRaisesRegex(ValueError, "单测预期与冻结契约不一致"):
            workbench_tacc._validate_profile_unit_tests(boundary_acc, bad_profile)

    def test_web_service_unit_tests_skip_cross_layer_http_input_mismatch_but_keep_category_gate(self):
        acceptance = [{
            "id": "ACC-01", "requirement_id": "R-01",
            "input": "访问 GET /api/health 与首页 /；修改数据后以管理员执行 POST /api/admin/reset",
            "expected": "health 返回 200；页面显示预置多学期数据；重置后恢复初始状态",
            "categories": ["normal"],
            "category_reasons": {"boundary": "无数值边界", "error": "由 ACC-02 覆盖"},
        }]
        profile = {
            "app_type": "web",
            "web": {"checks": []},
            "modules": {"M-01": {"unit_tests": [{
                "acc": ["ACC-01"],
                "category": "normal",
                "call": 'load_state("tests/_tmp/jiaowu_store_load.json")',
                "expect": {"current_term": "2025-2026-1"},
            }]}},
        }
        workbench_tacc._validate_profile_unit_tests(acceptance, profile, capability="web_service")

        # Excluded category must still be rejected even for web_service unit tests.
        profile["modules"]["M-01"]["unit_tests"][0]["category"] = "boundary"
        with self.assertRaisesRegex(ValueError, "类别不适用"):
            workbench_tacc._validate_profile_unit_tests(acceptance, profile, capability="web_service")


if __name__ == "__main__":
    unittest.main()
