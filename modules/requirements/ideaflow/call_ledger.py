"""统一调用账本：正常入口与检查点恢复共用同一份日志对账与索引。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from .storage import now_iso


def call_log_paths(target: Path) -> list[Path]:
    """返回本次运行可能写入的调用日志；target 通常为 discussion 目录。"""
    target = Path(target)
    paths = [target / "ai_calls.jsonl", target.parent / "ai_calls.jsonl",
             target.parent.parent / "ai_calls.jsonl"]
    discussion = target / "discussion"
    if discussion.is_dir():
        paths.extend(sorted(discussion.glob("*/ai_calls.jsonl")))
    seen: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved not in {item.resolve() for item in seen}:
            seen.append(path)
    return seen


def reconcile_call_ledger(paths: Iterable[Path], budget: dict[str, Any],
                          *, index_path: Path | None = None) -> dict[str, Any]:
    """按 call_id+attempt 去重日志中的实际请求，并与预算累计值对账。

    同一次请求可能同时出现在运行根目录和讨论目录；若旧适配器在内部重试时复用
    call_id，则用 attempt 区分实际请求，避免把重试折叠成一次。
    """
    unique: dict[str, dict[str, Any]] = {}
    source_counts: dict[str, int] = {}
    for path in paths:
        path = Path(path)
        if not path.is_file():
            continue
        try:
            lines = [json.loads(line) for line in path.read_text(
                encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            continue
        source_counts[str(path)] = len(lines)
        for index, row in enumerate(lines):
            if not isinstance(row, dict):
                continue
            call_id = str(row.get("call_id") or f"{path}:{index}")
            attempt = row.get("attempt")
            key = f"{call_id}:{attempt}" if attempt not in (None, "") else call_id
            unique[key] = row
    unique_count = len(unique)
    by_stage: dict[str, int] = {}
    for row in unique.values():
        stage_name = str(row.get("stage") or "")
        by_stage[stage_name] = by_stage.get(stage_name, 0) + 1
    previous = int(budget.get("total_calls") or 0)
    if unique_count:
        if previous != unique_count:
            budget.setdefault("legacy_counters", {})["total_calls"] = previous
        budget["total_calls"] = unique_count
    total_calls = int(budget.get("total_calls") or 0)
    error_rows = sum(1 for row in unique.values()
                     if str(row.get("status") or "") not in {"ok", ""})
    summary = {
        "unique_calls": unique_count,
        "request_rows": sum(source_counts.values()),
        "sources": source_counts,
        "by_stage": by_stage,
        "total_calls": total_calls,
        "budget_matches_ledger": total_calls == unique_count,
        "error_calls": error_rows,
        "cache_hits": int(budget.get("cache_hits") or 0),
        "revision_calls": int(budget.get("revision_calls") or 0),
        "local_recovery_calls": int(budget.get("local_recovery_calls") or 0),
        "reconciled_at": now_iso(),
    }
    budget["call_ledger"] = summary
    if index_path is not None:
        try:
            Path(index_path).write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return summary
