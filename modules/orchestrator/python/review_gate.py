"""Deterministic structured review for module review tasks (T{n}R).

Every issue carries a stable rule id, relative file path and line/column when
available. The review is intentionally deterministic (no self-certifying model
call); model assistance is limited to the repair loop in the orchestration
runtime after blocking findings are recorded.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import codegen
import style_gate

REVIEW_VERSION = "deterministic-review-v1"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _issue(rule: str, severity: str, file: str, line, column, message: str) -> dict:
    return {"rule": rule, "severity": severity, "file": file, "line": line,
            "column": column, "message": message}


def review_module(root, module: dict, scaffold: dict, *, task_id: str = "") -> dict:
    root = Path(root)
    issues: list[dict] = []
    files: list[str] = []
    sources: dict[str, str] = {}
    for key in ("file_path", "test_file"):
        relative = str(module.get(key) or "")
        if not relative:
            continue
        files.append(relative)
        path = root / relative
        if not path.is_file():
            issues.append(_issue("REVIEW-FILE-MISSING", "blocking", relative, 1, 1,
                                 "评审目标文件不存在"))
            continue
        try:
            sources[relative] = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            issues.append(_issue("REVIEW-FILE-UNREADABLE", "blocking", relative, 1, 1, str(exc)))

    for relative, source in sources.items():
        issues.extend(style_gate.check_source(source, relative))
    module_source = sources.get(str(module.get("file_path") or ""))
    if module_source is not None:
        for problem in codegen.validate_module_source(module_source, module, scaffold):
            issues.append(_issue("CONTRACT", "blocking", str(module["file_path"]),
                                 None, None, problem))
    test_relative = str(module.get("test_file") or "")
    test_source = sources.get(test_relative)
    if test_source is not None:
        for problem in codegen.validate_test_source_quality(test_source, module):
            issues.append(_issue("TEST-QUALITY", "blocking", test_relative, None, None, problem))

    issues.sort(key=lambda item: (item["severity"] != "blocking", item["file"],
                                  item.get("line") or 0, item.get("column") or 0, item["rule"]))
    blocking = sum(1 for item in issues if item["severity"] == "blocking")
    report = {
        "schema_version": "1.0",
        "review_version": REVIEW_VERSION,
        "task_id": task_id,
        "module_id": module.get("module_id"),
        "reviewer": "deterministic-style-contract",
        "style_version": style_gate.STYLE_VERSION,
        "files": sorted(files),
        "issues": issues,
        "counts": {"blocking": blocking, "advisory": len(issues) - blocking, "total": len(issues)},
        "status": "passed" if blocking == 0 else "failed",
        "created_at": _now(),
    }
    return report


def render(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)


def summary_text(report: dict) -> str:
    lines = [f"review {report.get('status')} module={report.get('module_id')} "
             f"blocking={report['counts']['blocking']} total={report['counts']['total']}"]
    for item in report.get("issues") or []:
        line = item.get("line") if item.get("line") is not None else "?"
        column = item.get("column") if item.get("column") is not None else "?"
        lines.append(f"[{item['rule']}] {item['file']}:{line}:{column} {item['message']}")
    return "\n".join(lines)


def report_path(root, task_id: str) -> tuple[Path, str]:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(task_id)) or "review"
    relative = f"reviews/{safe}.json"
    return Path(root) / relative, relative


def write_report(root, task_id: str, report: dict) -> str:
    path, relative = report_path(root, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(report), encoding="utf-8", newline="\n")
    return relative


def report_hash(report: dict) -> str:
    return hashlib.sha256(render(report).encode("utf-8")).hexdigest()
