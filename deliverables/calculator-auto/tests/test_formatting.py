"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。

模块：MOD-M-03（src/calccore/formatting.py）
骨架版本：revision 1；用例来源：规格 ACC / 已批准样例。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calccore.formatting import format_result  # noqa: E402


class FormattingTest(unittest.TestCase):
    """MOD-M-03：把数值渲染成命令行文本：整数不带小数点，非整数保留四位小数，inf/nan 直接拒绝"""

    def test_half_keeps_four_decimals(self):
        self.assertEqual(format_result(3.5), '3.5000')

    def test_third_keeps_four_decimals(self):
        self.assertEqual(format_result(0.3333333333333333), '0.3333')

    def test_float_noise_formats_cleanly(self):
        self.assertEqual(format_result(0.1 + 0.2), '0.3000')

    def test_integer_drops_decimal_point(self):
        self.assertEqual(format_result(7.0), '7')

    def test_negative_zero_is_zero(self):
        self.assertEqual(format_result(-0.0), '0')

    def test_tiny_value_rounds_to_zero(self):
        self.assertEqual(format_result(1e-300), '0')

    def test_non_finite_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            format_result(float('inf'))
        self.assertIn('non-finite result', str(ctx.exception))
