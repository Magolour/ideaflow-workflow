"""文本统计：单词数与字符数（非计算器试跑样例的模型回复夹具）。"""

from __future__ import annotations

from textstats.tokenizer import split_words


def summarize(text: str) -> dict:
    """返回 {"words": 单词数, "chars": 字符数}；非字符串输入抛 TypeError。"""
    if not isinstance(text, str):
        raise TypeError("text must be str")
    words = split_words(text)
    return {"words": len(words), "chars": len(text)}
