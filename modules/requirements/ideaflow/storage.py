"""落盘与内容哈希：各阶段共用的小工具。

所有中间产物都用“临时文件 + 原子替换”写入，避免中途失败留下半个 JSON；
内容哈希统一走 `content_hash`，保证 JSON 与 Markdown 指向同一版内容。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def canonical(payload: Any) -> str:
    """稳定序列化：键排序、无多余空格，用于计算哈希。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(payload: Any) -> str:
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def replace_with_retry(source: str | Path, target: str | Path,
                       attempts: int = 6) -> None:
    """Windows 上读文件的句柄会让 os.replace 短暂失败，重试即可。"""
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_text(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    replace_with_retry(tmp, target)
    return target


def write_json(path: str | Path, payload: Any) -> Path:
    return write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))
