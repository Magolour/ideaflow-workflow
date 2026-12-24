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


def _atomic_json(path: Path, payload: dict[str, Any], *, exclusive=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8", newline="\n")
        if exclusive:
            os.link(tmp, path)
        else:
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


def baseline_candidate(workspace, parent_baseline_path, *, cases_path=None, spec_path=None,
                       policy_path=None):
    from .cases import load_cases

    root = Path(workspace).resolve()
    source = Path(parent_baseline_path).resolve()
    if not root.is_dir() or source.is_relative_to(root):
        raise ValueError('父基线必须位于工程外')
    raw = source.read_bytes()
    parent = json.loads(raw)
    version = int(parent['version']) + 1
    if version < 2 or not parent.get('baseline_id') or not parent.get('protected_files'):
        raise ValueError('父基线无效')
    cases = Path(cases_path) if cases_path else root / 'tests/t_acc_cases.json'
    policy = Path(policy_path) if policy_path else Path(__file__).resolve().parents[2] / 'docs/testing_policy.json'
    spec_file = Path(spec_path) if spec_path else root / 'spec.json'
    if not spec_path and not spec_file.exists():
        spec_file = root.parent / 'spec.json'
    candidate = create_baseline(workspace=root, spec_path=spec_file, cases_path=cases,
                                policy_path=policy, approved_by='')
    if candidate['policy_ref'] != parent['policy_ref']:
        raise ValueError('测试基线升版不得更换考纲')
    if candidate['spec_ref']['spec_id'] != parent['spec_ref']['spec_id']:
        raise ValueError('父基线所属规格不匹配')
    rows = load_cases(cases)
    acceptance = json.loads(spec_file.read_bytes())['acceptance']
    expected = {row['id'] for row in acceptance}
    actual = {identifier for row in rows for identifier in row['acceptance_ids']}
    digest = hashlib.sha256(json.dumps(acceptance, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if (not expected or actual != expected or any(row.get('source_hash') and
            row['source_hash'].removeprefix('sha256:') != digest for row in rows)):
        raise ValueError('新规格的验收映射尚未就绪')
    before = {row['path']: row['sha256'] for row in parent['protected_files']}
    after = {row['path']: row['sha256'] for row in candidate['protected_files']}
    summary = dict(added=sorted(after.keys() - before.keys()), deleted=sorted(before.keys() - after.keys()),
                   modified=sorted(key for key in before.keys() & after.keys() if before[key] != after[key]),
                   case_manifest_changed=candidate['case_manifest_hash'] != parent['case_manifest_hash'])
    candidate.pop('approval')
    candidate.update(version=version, parent_hash=hashlib.sha256(raw).hexdigest(), diff_summary=summary)
    return candidate


def upgrade_baseline(workspace, *, parent_baseline_path, approved_by, reason, cases_path=None,
                     out_path=None, spec_path=None, policy_path=None, expected_candidate=None):
    if not all(isinstance(value, str) and value.strip() for value in (approved_by, reason)):
        raise ValueError('BASELINE_APPROVAL_REQUIRED: 必须提供批准人与理由')
    candidate = baseline_candidate(workspace, parent_baseline_path, cases_path=cases_path,
                                   spec_path=spec_path, policy_path=policy_path)
    if expected_candidate is not None and candidate != expected_candidate:
        raise ValueError('BASELINE_APPROVAL_REQUIRED: 待审批内容已变化，请重新审阅')
    target = (Path(out_path) if out_path else Path(parent_baseline_path).with_name(
        f"baseline-v{candidate['version']}.json")).resolve()
    if target.is_relative_to(Path(workspace).resolve()):
        raise ValueError('基线必须位于工程外')
    candidate.update(approved_by=approved_by.strip(), approval_reason=reason.strip(),
                     approval=dict(approved_by=approved_by.strip(), approved_at=_now(), reason=reason.strip()))
    _atomic_json(target, candidate, exclusive=True)
    return candidate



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
