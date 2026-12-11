"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。

模块：MOD-M-03（src/textstats/formatting.py）
骨架版本：revision 1；用例来源：规格 ACC / 已批准样例。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from textstats.formatting import format_summary  # noqa: E402


class FormattingTest(unittest.TestCase):
    """MOD-M-03：把统计字典渲染成 words=<n> chars=<n>，缺字段抛 ValueError"""

    def test_render_word_and_char_counts(self):
        self.assertEqual(format_summary({'words': 2, 'chars': 11}), 'words=2 chars=11')

    def test_render_zero_counts(self):
        self.assertEqual(format_summary({'words': 0, 'chars': 0}), 'words=0 chars=0')

    def test_missing_fields_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            format_summary({})
        self.assertIn('invalid summary', str(ctx.exception))
