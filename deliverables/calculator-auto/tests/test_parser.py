"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。

模块：MOD-M-01（src/calccore/parser.py）
骨架版本：revision 1；用例来源：规格 ACC / 已批准样例。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from calccore.parser import tokenize  # noqa: E402


class ParserTest(unittest.TestCase):
    """MOD-M-01：把表达式字符串切分为数字与运算符 token，合并一元正负号，拒绝非法字符与悬空运算符"""

    def test_tokens_with_precedence(self):
        self.assertEqual(tokenize('1 + 2 * 3'), ['1', '+', '2', '*', '3'])

    def test_negative_decimal_and_spaces(self):
        self.assertEqual(tokenize('  -2.5 * 4  '), ['-2.5', '*', '4'])

    def test_illegal_character(self):
        with self.assertRaises(ValueError) as ctx:
            tokenize('1 $ 2')
        self.assertIn('invalid expression', str(ctx.exception))
