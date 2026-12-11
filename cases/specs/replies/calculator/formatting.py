"""结果格式化：整数不带小数点，非整数保留四位小数，非有限值直接拒绝。

这是离线回放夹具里的“模型回复”，不是交付工程的源码位置。
"""

from __future__ import annotations

import math


def format_result(value: float) -> str:
    """把数值渲染成命令行输出文本；inf/nan 抛 ValueError。"""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite result")
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.4f}"
