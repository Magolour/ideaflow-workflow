"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。

模块：MOD-M-02（src/calccore/ops.py）
骨架版本：revision 1；用例来源：规格 ACC / 已批准样例。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calccore.ops import evaluate  # noqa: E402


class OpsTest(unittest.TestCase):
    """MOD-M-02：基于词法 token 做递归下降求值，先乘除后加减并支持括号，除法按实数计算，除零抛错"""

    def test_integer_addition(self):
        self.assertEqual(evaluate('3 + 4'), 7)

    def test_multiplication_before_addition(self):
        self.assertEqual(evaluate('1 + 2 * 3'), 7)

    def test_parentheses_first(self):
        self.assertEqual(evaluate('(1 + 2) * 3'), 9)

    def test_nested_parentheses(self):
        self.assertEqual(evaluate('((1 + 2)) * 3'), 9)

    def test_division_result(self):
        self.assertEqual(evaluate('7 / 2'), 3.5)

    def test_tiny_decimal_precision(self):
        self.assertAlmostEqual(evaluate('0.000001 + 0.000002'), 3e-06, places=9)

    def test_zero_numerator(self):
        self.assertEqual(evaluate('0 / 5'), 0)

    def test_empty_expression(self):
        with self.assertRaises(ValueError) as ctx:
            evaluate('')
        self.assertIn('invalid expression', str(ctx.exception))

    def test_division_by_zero(self):
        with self.assertRaises(ZeroDivisionError) as ctx:
            evaluate('1 / 0')
        self.assertIn('division by zero', str(ctx.exception))

    def test_trailing_operator(self):
        with self.assertRaises(ValueError) as ctx:
            evaluate('2 +')
        self.assertIn('invalid expression', str(ctx.exception))

    def test_unclosed_parenthesis(self):
        with self.assertRaises(ValueError) as ctx:
            evaluate('(1 + 2')
        self.assertIn('invalid expression', str(ctx.exception))
