"""耗时模型调用的完成进度；不改变调用、超时或重试语义。"""
from __future__ import annotations

import time


def call_with_progress(call, progress, label, *, interval=15.0):
    """只在校验结果前上报完成/失败耗时，避免等待期间刷屏。"""
    if progress is None:
        return call()
    started = time.monotonic()
    try:
        result = call()
    except Exception:
        progress(f"{label}：调用未完成，耗时 {int(time.monotonic() - started)} 秒")
        raise
    else:
        progress(f"{label}：模型已返回，耗时 {int(time.monotonic() - started)} 秒")
        return result
