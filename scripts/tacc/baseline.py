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


def baseline_candidate_core(candidate):
    return {key: candidate[key] for key in (
        "schema_version", "baseline_id", "version", "parent_hash", "spec_ref", "policy_ref",
        "case_manifest_hash", "protected_globs", "protected_files", "diff_summary", "policy_migration_hash",
        "policy_version", "capability") if key in candidate or key not in {
            "policy_migration_hash", "policy_version", "capability"}}


def candidate_hash(candidate):
    body = json.dumps(baseline_candidate_core(candidate), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode()).hexdigest()


def _file_bytes(payload):
    if "baseline_file_sha256" in payload:
        raise ValueError("baseline_file_sha256 must be stored externally")
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def expected_baseline_file_sha256(payload):
    return hashlib.sha256(_file_bytes(payload)).hexdigest()


def archive_cases(directory, version, cases_path, expected_hash):
    target = Path(directory) / f"cases-v{version}.json"
    if target.is_symlink():
        raise ValueError("CASE_ARCHIVE_MISMATCH")
    if target.exists():
        raw = target.read_bytes()
    else:
        raw = cases_path if isinstance(cases_path, bytes) else Path(cases_path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_hash:
        raise ValueError("CASE_ARCHIVE_MISMATCH")
    if not target.exists():
        _atomic_bytes(target, raw, exclusive=True)
    if sha256_file(target) != expected_hash:
        raise ValueError("CASE_ARCHIVE_MISMATCH")
    return target


def _atomic_json(path, payload, *, exclusive=False):
    _atomic_bytes(path, _file_bytes(payload), exclusive=exclusive)


def _atomic_bytes(path: Path, raw: bytes, *, exclusive=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        tmp.write_bytes(raw)
        if exclusive:
            os.link(tmp, path)
        else:
            from win_process import replace_with_retry
            replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class _BaselineDocument(dict):
    """Keep the original case bytes in memory until save, outside the JSON body."""
    case_bytes: bytes


def create_baseline(*, workspace: str | Path, cases_path: str | Path,
                    policy_path: str | Path, spec_path: str | Path,
                    approved_by: str, reason: str = "", policy_version="legacy", capability=None) -> dict[str, Any]:
    root = Path(workspace).resolve()
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
    policy_hash = sha256_file(Path(policy_path))
    case_bytes = Path(cases_path).read_bytes()
    case_hash = hashlib.sha256(case_bytes).hexdigest()
    files = snapshot(root)
    fingerprint = hashlib.sha256(json.dumps({
        "spec": spec.get("spec_id"),
        "version": spec.get("version"),
        "case": case_hash,
        "policy": policy_hash,
        "files": files,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    document = _BaselineDocument({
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
    })
    if policy_version not in ("legacy", "v2"):
        raise ValueError("invalid Web quality policy")
    if policy_version == "v2" or capability:
        expected = (spec.get("delivery_contract") or {}).get("capability")
        if expected and capability and expected != capability:
            raise ValueError("capability mismatch")
        capability = capability or expected
        if capability not in ("cli", "static_web", "web_service"):
            raise ValueError("missing trusted capability")
        document.update(policy_version=policy_version, capability=capability)
    document.spec_bytes = Path(spec_path).read_bytes()
    document.case_bytes = case_bytes
    return document


def baseline_candidate(workspace, parent_baseline_path, *, cases_path=None, spec_path=None,
                       policy_path=None, approved_amended_ids=(), policy_migration_authorization=None,
                       legacy_same_spec=False):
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
    policy = Path(policy_path) if policy_path else resolve_policy(parent['policy_ref'])
    spec_file = Path(spec_path) if spec_path else root / 'spec.json'
    if not spec_path and not spec_file.exists():
        spec_file = root.parent / 'spec.json'
    candidate = create_baseline(workspace=root, spec_path=spec_file, cases_path=cases,
                                policy_path=policy, approved_by='', policy_version=parent.get("policy_version", "legacy"),
                                capability=parent.get("capability"))
    candidate['parent_hash'] = hashlib.sha256(raw).hexdigest()
    _migration(parent, candidate, policy_migration_authorization)
    if candidate['spec_ref']['spec_id'] != parent['spec_ref']['spec_id']:
        raise ValueError('父基线所属规格不匹配')
    rows = load_cases(cases)
    acceptance = json.loads(spec_file.read_bytes())['acceptance']
    previous_path = source.with_name(f"cases-v{version-1}.json")
    if not previous_path.exists():
        previous_path = cases
    if sha256_file(previous_path) != parent['case_manifest_hash']:
        raise ValueError('CASE_ARCHIVE_MISMATCH')
    previous = json.loads(previous_path.read_bytes())['cases']
    incoming = json.loads(cases.read_bytes())['cases']
    old_spec = source.with_name(f"spec-v{version-1}.json")
    old_acceptance = []
    if old_spec.exists():
        if sha256_file(old_spec) != parent['spec_ref']['hash']:
            raise ValueError('SPEC_ARCHIVE_MISMATCH')
        old_acceptance = json.loads(old_spec.read_bytes())['acceptance']
    if merge_cases(previous, incoming, old_acceptance, acceptance, approved_amended_ids) != incoming:
        raise ValueError('CASE_DELETED_OR_REORDERED')
    inherited = {c['case_id'] for c, n in zip(previous, incoming) if c == n}
    expected = {row['id'] for row in acceptance}
    actual = {identifier for row in rows for identifier in row['acceptance_ids']}
    digest = hashlib.sha256(json.dumps(acceptance, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if (not expected or actual != expected or any(row['case_id'] not in inherited and row.get('source_hash') and
            row['source_hash'].removeprefix('sha256:') != digest for row in rows)):
        raise ValueError('新规格的验收映射尚未就绪')
    before = {row['path']: row['sha256'] for row in parent['protected_files']}
    after = {row['path']: row['sha256'] for row in candidate['protected_files']}
    summary = dict(added=sorted(after.keys() - before.keys()), deleted=sorted(before.keys() - after.keys()),
                   modified=sorted(key for key in before.keys() & after.keys() if before[key] != after[key]),
                   case_manifest_changed=candidate['case_manifest_hash'] != parent['case_manifest_hash'])
    immutable = set(before) - {'tests/t_acc_cases.json'}
    if any(after.get(k) != before[k] for k in immutable) and not (
            legacy_same_spec and candidate['spec_ref'] == parent['spec_ref']
            and not json.loads(spec_file.read_bytes()).get('parent_snapshot_ref')
            and 'layout_mode' not in json.loads(spec_file.read_bytes())):
        raise ValueError('IMMUTABLE_PARENT_FILE')
    summary['test_source_diff'] = [p for p in summary['added'] if p.endswith('.py')]
    candidate.pop('approval')
    candidate.update(version=version, parent_hash=hashlib.sha256(raw).hexdigest(), diff_summary=summary)
    candidate["candidate_hash"] = candidate_hash(candidate)
    return dict(candidate)


def prepare_baseline_intent(candidate, approved_by, reason, approved_at):
    if candidate_hash(candidate) != candidate.get("candidate_hash"):
        raise ValueError("BASELINE_CANDIDATE_MISMATCH")
    payload = dict(baseline_candidate_core(candidate), candidate_hash=candidate["candidate_hash"],
                   approved_by=approved_by, approval_reason=reason,
                   approval=dict(approved_by=approved_by, approved_at=approved_at, reason=reason))
    intent = dict(version=payload["version"], parent_hash=payload["parent_hash"],
                  candidate_hash=payload["candidate_hash"], approved_by=approved_by,
                  approved_at=approved_at, reason=reason,
                  expected_baseline_file_sha256=expected_baseline_file_sha256(payload))
    return payload, intent


def upgrade_baseline(workspace, *, parent_baseline_path, approved_by, reason, cases_path=None,
                     out_path=None, spec_path=None, policy_path=None, expected_candidate=None,
                     approved_amended_ids=(), policy_migration_authorization=None,
                     legacy_same_spec=False, resume=False):
    if not all(isinstance(value, str) and value.strip() for value in (approved_by, reason)):
        raise ValueError('BASELINE_APPROVAL_REQUIRED: 必须提供批准人与理由')
    candidate = baseline_candidate(workspace, parent_baseline_path, cases_path=cases_path,
                                   spec_path=spec_path, policy_path=policy_path,
                                   approved_amended_ids=approved_amended_ids,
                                   policy_migration_authorization=policy_migration_authorization,
                                   legacy_same_spec=legacy_same_spec)
    if expected_candidate is not None and candidate != expected_candidate:
        raise ValueError('BASELINE_APPROVAL_REQUIRED: 待审批内容已变化，请重新审阅')
    target = (Path(out_path) if out_path else Path(parent_baseline_path).with_name(
        f"baseline-v{candidate['version']}.json")).resolve()
    if target.is_relative_to(Path(workspace).resolve()):
        raise ValueError('基线必须位于工程外')
    parent = Path(parent_baseline_path).resolve()
    if sha256_file(parent) != candidate["parent_hash"]:
        raise ValueError("BASELINE_PARENT_MISMATCH")
    cases = Path(cases_path) if cases_path else Path(workspace) / "tests/t_acc_cases.json"
    writing = target.with_suffix(".intent.writing")
    final = target.with_suffix(".intent.json")
    if writing.is_symlink() or final.is_symlink():
        raise ValueError("BASELINE_LINK")
    prior = json.loads(writing.read_bytes()) if resume and writing.exists() else None
    payload, intent = prepare_baseline_intent(candidate, approved_by.strip(), reason.strip(),
                                              prior["approved_at"] if prior else _now())
    if prior is None:
        if target.exists() or final.exists():
            raise FileExistsError(target)
        _atomic_json(writing, intent, exclusive=True)
    elif prior != intent:
        raise ValueError("BASELINE_INTENT_CONFLICT")
    spec_file = Path(spec_path) if spec_path else Path(workspace) / "spec.json"
    if not spec_path and not spec_file.exists():
        spec_file = spec_file.parent.parent / "spec.json"
    _archive_spec(target.parent, candidate["version"], spec_file.read_bytes(), candidate["spec_ref"]["hash"])
    archive_cases(parent.parent, candidate["version"] - 1, cases, load_baseline(parent)["case_manifest_hash"])
    archive_cases(target.parent, candidate["version"], cases, candidate["case_manifest_hash"])
    if not target.exists():
        _atomic_json(target, payload, exclusive=True)
    elif not prior:
        raise FileExistsError(target)
    if sha256_file(target) != intent["expected_baseline_file_sha256"]:
        raise ValueError("BASELINE_FILE_MISMATCH")
    if not final.exists():
        _atomic_json(final, intent, exclusive=True)
    if final.read_bytes() != _file_bytes(intent):
        raise ValueError("BASELINE_INTENT_CONFLICT")
    writing.unlink()
    return payload



def save_baseline(baseline: dict[str, Any], path: str | Path) -> Path:
    target = Path(path)
    if isinstance(baseline, _BaselineDocument):
        _archive_spec(target.parent, baseline["version"], baseline.spec_bytes, baseline["spec_ref"]["hash"])
        archive_cases(target.parent, baseline["version"], baseline.case_bytes, baseline["case_manifest_hash"])
    _atomic_json(target, baseline, exclusive=True)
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


def resolve_policy(ref):
    docs = Path(__file__).resolve().parents[2] / 'docs'
    for path in [*sorted((docs / 'policies').glob('testing_policy.v*.json')), docs / 'testing_policy.json']:
        if path.is_file() and sha256_file(path) == ref['hash']:
            data = json.loads(path.read_bytes())
            if all(data[k] == ref[k] for k in ('policy_id', 'version')):
                return path
    raise ValueError('POLICY_ARCHIVE_MISSING')


def merge_cases(previous, incoming, old_acceptance, acceptance, approved_amended_ids=()):
    old = {row['id']: row for row in old_acceptance}
    current = {row['id']: row for row in acceptance}
    actual = {key for key in old.keys() & current.keys() if old[key] != current[key]}
    eligible = actual & set(approved_amended_ids)
    by_id = {c['case_id']: c for c in incoming}
    if len(by_id) != len(incoming):
        raise ValueError('DUPLICATE_CASE')
    merged = []
    for case in previous:
        key = case['case_id']
        replacement = by_id.pop(key, case)
        if replacement != case:
            ids = set(case['acceptance_ids'])
            if (not ids or not ids <= eligible or set(replacement['acceptance_ids']) != ids
                    or case['category'] != replacement['category']):
                raise ValueError('CASE_DRIFT: ' + key)
        merged.append(replacement)
    return merged + list(by_id.values())


def _archive_spec(directory, version, raw, expected):
    target = directory / f'spec-v{version}.json'
    if target.is_symlink() or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('SPEC_ARCHIVE_MISMATCH')
    if not target.exists():
        _atomic_bytes(target, raw, exclusive=True)
    if sha256_file(target) != expected:
        raise ValueError('SPEC_ARCHIVE_MISMATCH')


def _migration(parent, candidate, authorization):
    before, after = parent['policy_ref'], candidate['policy_ref']
    if before == after and authorization is None:
        return
    if (before['version'] != 2 or after['version'] != 3 or before['policy_id'] != after['policy_id']
            or not isinstance(authorization, dict) or authorization.get('approved_by') != 'human:成员6'
            or not str(authorization.get('reason') or '').strip()
            or authorization.get('from_hash') != before['hash']
            or authorization.get('to_hash') != after['hash']
            or authorization.get('parent_hash') != candidate['parent_hash']):
        raise ValueError('POLICY_MIGRATION_UNAUTHORIZED: 不得更换考纲')
    resolve_policy(before)
    resolve_policy(after)
    candidate['policy_migration_hash'] = hashlib.sha256(json.dumps(
        authorization, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
