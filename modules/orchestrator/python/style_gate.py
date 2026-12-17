"""Deterministic PEP8-style gate for generated Python sources.

The project profile follows PEP 8 with a practical maximum line length of 100
characters. Rules are pure-Python and deterministic so they behave the same on
Windows and Linux and do not depend on an external formatter being installed.
"""
from __future__ import annotations

import ast

STYLE_VERSION = "pep8-100-v1"
MAX_LINE_LENGTH = 100

STYLE_RULES_TEXT = (
    "编码规范（PEP 8，项目约定最大行宽 100 字符，规则编号可被审查引用）："
    "STYLE-E501 每行不超过100字符；STYLE-W191 使用4空格缩进，禁止tab；"
    "STYLE-W291/W293 行尾不得有多余空白；STYLE-W292/W391 文件以单个换行结束且末尾不多空行；"
    "STYLE-E401 禁止一行 import 多个模块；STYLE-E711/E712 与 None 用 is/is not，"
    "与 True/False 不用 ==/!=；STYLE-E722 禁止裸 except（须捕获具体异常）。"
    "修改或返修时只改必要代码，不得用 noqa、注释或改测试来规避规范。"
)


def _issue(rule: str, path: str, line: int, column: int, message: str) -> dict:
    return {"rule": rule, "severity": "blocking", "file": path,
            "line": line, "column": column, "message": message}


def check_source(source: str, path: str = "<string>") -> list[dict]:
    """Return structured style issues; empty list means the source passes."""
    issues: list[dict] = []
    text = str(source or "")
    lines = text.splitlines()
    for number, line in enumerate(lines, 1):
        if len(line) > MAX_LINE_LENGTH:
            issues.append(_issue("STYLE-E501", path, number, MAX_LINE_LENGTH + 1,
                                 f"行宽 {len(line)} 超过上限 {MAX_LINE_LENGTH}"))
        if line.rstrip(" \t") != line:
            if not line.strip():
                issues.append(_issue("STYLE-W293", path, number,
                                     len(line.rstrip(" \t")) + 1, "空行含空白字符"))
            else:
                issues.append(_issue("STYLE-W291", path, number,
                                     len(line.rstrip(" \t")) + 1, "行尾有多余空白"))
        leading = line[:len(line) - len(line.lstrip(" \t"))]
        if "\t" in leading:
            issues.append(_issue("STYLE-W191", path, number,
                                 leading.index("\t") + 1, "缩进包含 tab，请使用 4 空格"))
    if text and not text.endswith("\n"):
        issues.append(_issue("STYLE-W292", path, len(lines), len(lines[-1]) + 1,
                             "文件末尾缺少换行"))
    if text.endswith("\n\n"):
        issues.append(_issue("STYLE-W391", path, len(lines) + 1, 1, "文件末尾存在多余空行"))
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return issues
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and len(node.names) > 1:
            issues.append(_issue("STYLE-E401", path, node.lineno, node.col_offset + 1,
                                 "一行 import 了多个模块"))
        elif isinstance(node, ast.ExceptHandler) and node.type is None:
            issues.append(_issue("STYLE-E722", path, node.lineno, node.col_offset + 1,
                                 "禁止裸 except，请捕获具体异常"))
        elif isinstance(node, ast.Compare):
            for op, comparator in zip(node.ops, node.comparators):
                if isinstance(comparator, ast.Constant) and comparator.value is None:
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        rule = "STYLE-E711"
                        message = "与 None 比较应使用 is / is not"
                    else:
                        continue
                elif isinstance(comparator, ast.Constant) and isinstance(comparator.value, bool):
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        rule = "STYLE-E712"
                        message = "与 True/False 比较应使用 is / is not"
                    else:
                        continue
                else:
                    continue
                issues.append(_issue(rule, path, node.lineno, node.col_offset + 1, message))
    return sorted(issues, key=lambda item: (item["file"], item["line"] or 0,
                                            item["column"] or 0, item["rule"]))


def check_files(root, entries) -> list[dict]:
    """Check [(relative_path, source_text_or_None)]; missing sources become issues."""
    issues: list[dict] = []
    for path, source in entries:
        if source is None:
            issues.append(_issue("STYLE-FILE-MISSING", str(path), 1, 1, "待检查文件不存在"))
            continue
        issues.extend(check_source(source, str(path)))
    return issues


def format_issues(issues: list[dict]) -> str:
    lines = []
    for item in issues:
        line = item.get("line") if item.get("line") is not None else "?"
        column = item.get("column") if item.get("column") is not None else "?"
        rule = item.get("rule")
        lines.append(f"[{rule}] {item.get('file')}:{line}:{column} {item.get('message')}")
    return "\n".join(lines) or "（无规范问题）"


def summary(issues: list[dict]) -> dict:
    counts = {"blocking": len(issues), "total": len(issues)}
    return {"style_version": STYLE_VERSION, "counts": counts,
            "issues": issues, "status": "failed" if issues else "passed"}
