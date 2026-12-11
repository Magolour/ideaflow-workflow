"""把统计结果渲染成一行文本（非计算器试跑样例的模型回复夹具）。"""

from __future__ import annotations


def format_summary(summary: dict) -> str:
    """输出 `words=<n> chars=<n>`；缺字段或类型不对抛 ValueError。"""
    if not isinstance(summary, dict) or "words" not in summary or "chars" not in summary:
        raise ValueError("invalid summary")
    return f"words={int(summary['words'])} chars={int(summary['chars'])}"
