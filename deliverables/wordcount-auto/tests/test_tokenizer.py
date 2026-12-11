"""由 IdeaFlow 依据测试考纲 v1 自动生成的模块单测。

模块：MOD-M-01（src/textstats/tokenizer.py）
骨架版本：revision 1；用例来源：规格 ACC / 已批准样例。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from textstats.tokenizer import split_words  # noqa: E402


class TokenizerTest(unittest.TestCase):
    """MOD-M-01：把文本按字母数字切分成小写单词，非字符串输入抛 TypeError"""

    def test_words_are_lowercased(self):
        self.assertEqual(split_words('Hello, world!'), ['hello', 'world'])

    def test_blank_text_has_no_words(self):
        self.assertEqual(split_words('   '), [])

    def test_non_string_rejected(self):
        with self.assertRaises(TypeError) as ctx:
            split_words(123)
        self.assertIn('text must be str', str(ctx.exception))
