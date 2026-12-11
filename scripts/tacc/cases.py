"""T-ACC case manifest loading and validation."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

CATEGORIES = ("normal", "boundary", "error")
LEVELS = ("unit", "integration", "external")
FRAMEWORKS = ("unittest", "pytest")
CASE_ID = re.compile(r"^CASE-[A-Za-z0-9_-]+$")
ACCEPTANCE_ID = re.compile(r"^ACC-[A-Za-z0-9_-]+$")


class CaseError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CaseError("INVALID_CASE", f"{field} 必须是非空字符串")
    return value.strip()


def load_cases(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    if not source.is_file():
        raise CaseError("CASE_FILE_MISSING", f"找不到 case 映射：{source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CaseError("CASE_FILE_INVALID", f"case 映射不可读：{error}") from None
    if not isinstance(data, dict) or data.get("schema_version") != "1.0":
        raise CaseError("CASE_FILE_INVALID", "case 映射 schema_version 必须为 1.0")
    rows = data.get("cases")
    if not isinstance(rows, list) or not rows:
        raise CaseError("CASE_FILE_EMPTY", "case 映射不能为空")
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise CaseError("INVALID_CASE", f"cases[{index}] 必须是对象")
        identifier = _text(row.get("case_id"), f"cases[{index}].case_id")
        if not CASE_ID.fullmatch(identifier):
            raise CaseError("INVALID_CASE", f"case_id 非法：{identifier!r}")
        if identifier in seen:
            raise CaseError("DUPLICATE_CASE", f"case_id 重复：{identifier}")
        seen.add(identifier)
        acceptance_ids = row.get("acceptance_ids")
        if not isinstance(acceptance_ids, list) or not acceptance_ids:
            raise CaseError("INVALID_CASE", f"{identifier}.acceptance_ids 不能为空")
        for acceptance_id in acceptance_ids:
            if not isinstance(acceptance_id, str) or not ACCEPTANCE_ID.fullmatch(acceptance_id):
                raise CaseError("INVALID_CASE", f"{identifier} 引用了非法 ACC：{acceptance_id!r}")
        category = row.get("category")
        if category not in CATEGORIES:
            raise CaseError("INVALID_CASE", f"{identifier}.category 非法：{category!r}")
        level = row.get("level")
        if level not in LEVELS:
            raise CaseError("INVALID_CASE", f"{identifier}.level 非法：{level!r}")
        framework = row.get("framework")
        if framework not in FRAMEWORKS:
            raise CaseError("INVALID_CASE", f"{identifier}.framework 非法：{framework!r}")
        test_ref = _text(row.get("test_ref"), f"{identifier}.test_ref")
        expected = row.get("expected")
        if not isinstance(expected, dict) or not expected:
            raise CaseError("INVALID_CASE", f"{identifier}.expected 必须是非空对象")
        oracle = _text(row.get("oracle_ref"), f"{identifier}.oracle_ref")
        timeout = row.get("timeout_seconds")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise CaseError("INVALID_CASE", f"{identifier}.timeout_seconds 必须是有限正数")
        normalized = {
            "case_id": identifier,
            "acceptance_ids": list(dict.fromkeys(acceptance_ids)),
            "category": category,
            "level": level,
            "framework": framework,
            "test_ref": test_ref,
            "expected": dict(expected),
            "oracle_ref": oracle,
            "timeout_seconds": float(timeout),
        }
        for optional in ("module_ids", "export_refs", "execution"):
            if optional in row:
                normalized[optional] = row[optional]
        cases.append(normalized)
    return cases
