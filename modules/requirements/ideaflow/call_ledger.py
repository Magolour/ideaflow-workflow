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


def _call_row_key(row: dict[str, Any], fallback: str) -> str:
    call_id = str(row.get("call_id") or "").strip()
    attempt = row.get("attempt")
    if call_id:
        return f"{call_id}:{attempt}" if attempt not in (None, "") else call_id
    return fallback


def read_call_rows(path: str | Path) -> list[dict[str, Any]]:
    target = Path(path)
    if not target.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        return []
    return rows


def dedupe_call_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        key = _call_row_key(row, f"row:{index}:{json.dumps(row, sort_keys=True, ensure_ascii=False)}")
        if key not in unique:
            order.append(key)
        unique[key] = row
    return [unique[key] for key in order]


def dedupe_call_log(path: str | Path) -> int:
    """原地去除同一 call_id+attempt 的重复行，返回去重后的行数。"""
    target = Path(path)
    if not target.is_file():
        return 0
    rows = dedupe_call_rows(read_call_rows(target))
    try:
        target.write_text("".join(json.dumps(row, ensure_ascii=False) + chr(10)
                                  for row in rows), encoding="utf-8")
    except OSError:
        return len(rows)
    return len(rows)


def merge_call_log(source: str | Path, destination: str | Path) -> int:
    """把来源日志合并到目标日志；同 call_id+attempt 不重复追加。"""
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = [*read_call_rows(target), *read_call_rows(source)]
    merged = dedupe_call_rows(rows)
    try:
        target.write_text("".join(json.dumps(row, ensure_ascii=False) + chr(10)
                                  for row in merged), encoding="utf-8")
    except OSError:
        pass
    return len(merged)


def unique_call_count(path: str | Path) -> int:
    return len(dedupe_call_rows(read_call_rows(path)))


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
            key = _call_row_key(row, f"{path}:{index}")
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
