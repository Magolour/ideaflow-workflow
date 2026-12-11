"""T-ACC baseline: freeze protected tests/config/case data and detect changes."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROTECTED_GLOBS = ("tests/**",)
PROTECTED_NAMES = {"conftest.py", "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"}
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _protected(workspace: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(workspace)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        if path.suffix in {".pyc", ".pyo"}:
            continue
        if relative.as_posix().startswith("tests/") or path.name in PROTECTED_NAMES:
            files.append(path)
    return files


def snapshot(workspace: str | Path) -> list[dict[str, Any]]:
    root = Path(workspace).resolve()
    rows = []
    for path in _protected(root):
        rows.append({
            "path": path.relative_to(root).as_posix(),
            "size": path.stat().st_size,
            "sha256": sha256_file(path),
        })
    return rows


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def create_baseline(*, workspace: str | Path, cases_path: str | Path,
                    policy_path: str | Path, spec_path: str | Path,
                    approved_by: str, reason: str = "") -> dict[str, Any]:
    root = Path(workspace).resolve()
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    policy_hash = sha256_file(Path(policy_path))
    case_hash = sha256_file(Path(cases_path))
    files = snapshot(root)
    fingerprint = hashlib.sha256(json.dumps({
        "spec": spec.get("spec_id"),
        "version": spec.get("version"),
        "case": case_hash,
        "policy": policy_hash,
        "files": files,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return {
        "schema_version": "1.0",
        "baseline_id": f"BASELINE-{fingerprint[:16]}",
        "version": 1,
        "parent_hash": "",
        "spec_ref": {
            "spec_id": spec.get("spec_id"),
            "version": spec.get("version"),
            "hash": sha256_file(Path(spec_path)),
        },
        "policy_ref": {
            "policy_id": policy.get("policy_id"),
            "version": policy.get("version"),
            "hash": policy_hash,
        },
        "case_manifest_hash": case_hash,
        "protected_globs": list(PROTECTED_GLOBS),
        "protected_files": files,
        "approval": {
            "approved_by": approved_by,
            "approved_at": _now(),
            "reason": reason,
        },
    }


def save_baseline(baseline: dict[str, Any], path: str | Path) -> Path:
    target = Path(path)
    _atomic_json(target, baseline)
    return target


def load_baseline(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def compare(baseline: dict[str, Any], workspace: str | Path,
            *, cases_path: str | Path | None = None,
            spec_path: str | Path | None = None,
            policy_path: str | Path | None = None) -> list[dict[str, Any]]:
    root = Path(workspace).resolve()
    previous = {row["path"]: row for row in baseline.get("protected_files") or []}
    current = {row["path"]: row for row in snapshot(root)}
    issues: list[dict[str, Any]] = []
    for path in sorted(set(previous) | set(current)):
        before, after = previous.get(path), current.get(path)
        if before and not after:
            issues.append({"kind": "deleted", "path": path})
        elif not before and after:
            issues.append({"kind": "added", "path": path})
        elif before["sha256"] != after["sha256"]:
            issues.append({"kind": "modified", "path": path,
                           "expected": before["sha256"], "actual": after["sha256"]})
    if cases_path is not None:
        actual = sha256_file(Path(cases_path))
        if actual != baseline.get("case_manifest_hash"):
            issues.append({"kind": "case_manifest_changed", "path": str(cases_path),
                           "expected": baseline.get("case_manifest_hash"),
                           "actual": actual})
    if spec_path is not None:
        actual = sha256_file(Path(spec_path))
        expected = (baseline.get("spec_ref") or {}).get("hash")
        if actual != expected:
            issues.append({"kind": "spec_changed", "path": str(spec_path),
                           "expected": expected, "actual": actual})
    if policy_path is not None:
        actual = sha256_file(Path(policy_path))
        expected = (baseline.get("policy_ref") or {}).get("hash")
        if actual != expected:
            issues.append({"kind": "policy_changed", "path": str(policy_path),
                           "expected": expected, "actual": actual})
    return issues
