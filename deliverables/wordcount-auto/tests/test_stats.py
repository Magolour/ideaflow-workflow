"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。

模块：MOD-M-02（src/textstats/stats.py）
骨架版本：revision 1；用例来源：规格 ACC / 已批准样例。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from textstats.stats import summarize  # noqa: E402


class StatsTest(unittest.TestCase):
    """MOD-M-02：复用分词模块，统计单词数与字符数并返回字典"""

    def test_hello_world_counts(self):
        self.assertEqual(summarize('Hello world'), {'words': 2, 'chars': 11})

    def test_empty_text_counts_zero(self):
        self.assertEqual(summarize(''), {'words': 0, 'chars': 0})

    def test_none_rejected(self):
        with self.assertRaises(TypeError) as ctx:
            summarize(None)
        self.assertIn('text must be str', str(ctx.exception))
