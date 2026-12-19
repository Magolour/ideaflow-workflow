"""Record the actual imported spec bytes and hash provenance scopes.

External spec imports are not verified upstream history: the sidecar keeps the
real input hashes so later evidence can tell what was imported without faking a
snapshot, review, workspace or acceptance report that the source never
provided. Each hash scope records its canonical input and algorithm so hashes
from different layers are never compared as if they meant the same thing.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path


HASH_SCOPE_SCHEMA = "hash-scope-v1"


def _placeholder_hash(value) -> bool:
    if not isinstance(value, str):
        return True
    text = value.removeprefix("sha256:").strip().lower()
    if len(text) != 64:
        return True
    return len(set(text)) <= 2


def _recorded_at() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_digest(value) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _scope(scope: str, *, subject: str, value: str | None, verified: bool,
           declared: str | None = None, matches_declared: bool | None = None,
           status: str = "", note: str = "",
           algorithm: str = "sha256-canonical-json-v1") -> dict:
    return {
        "scope": scope,
        "algorithm": algorithm,
        "subject": subject,
        "value": value,
        "declared": declared,
        "matches_declared": matches_declared,
        "verified": bool(verified),
        "status": status or ("verified" if verified else "unverified"),
        "note": note,
        "recorded_at": _recorded_at(),
    }


def spec_scope(spec: dict) -> dict:
    """规格正文哈希：与 spec_gate.spec_body_hash 使用同一作用域。"""
    try:
        from spec_gate import spec_body_hash
        computed = spec_body_hash(spec)
    except Exception:  # noqa: BLE001
        body = {key: value for key, value in spec.items()
                if key not in {"hash", "status", "created_at", "revisions",
                               "escalation", "review"}}
        computed = _canonical_digest(body)
    declared = str(spec.get("hash") or "").removeprefix("sha256:").strip().lower()
    if not declared:
        return _scope("spec", subject="spec body excluding derived metadata",
                      value=computed, declared=None, matches_declared=False,
                      verified=False, status="legacy_unverified",
                      note="规格未提供可核对的正文 hash；保留计算值但不伪造历史批准")
    if declared != computed:
        return _scope("spec", subject="spec body excluding derived metadata",
                      value=computed, declared=declared, matches_declared=False,
                      verified=False, status="hash_mismatch",
                      note="规格声明 hash 与当前正文计算结果不一致")
    return _scope("spec", subject="spec body excluding derived metadata",
                  value=computed, declared=declared, matches_declared=True,
                  verified=True)


def acceptance_scope(spec: dict) -> dict:
    """验收矩阵哈希：只覆盖冻结的 acceptance 数组，不混入报告或工作区。"""
    acceptance = spec.get("acceptance")
    if not isinstance(acceptance, list) or not acceptance:
        return _scope("acceptance", subject="spec.acceptance matrix", value=None,
                      declared=None, verified=False, status="not_available",
                      note="规格未提供 acceptance 数组，不能声称验收映射已核对")
    return _scope("acceptance", subject="spec.acceptance matrix",
                  value=_canonical_digest(acceptance), verified=True)


def workspace_scope(root: str | Path | None) -> dict:
    """工作区哈希：与 execution_contract.digest(workspace_files) 同一口径。"""
    if root is None:
        return _scope("workspace", subject="workspace files digest", value=None,
                      verified=False, status="not_recorded",
                      note="尚未提供工程工作区，不能生成工作区哈希")
    try:
        from execution_contract import digest, workspace_files
        files = workspace_files(Path(root))
        value = digest(files)
        return _scope("workspace", subject="execution_contract.digest(workspace_files)",
                      value=value, verified=True, note=f"files={len(files)}")
    except Exception as exc:  # noqa: BLE001
        return _scope("workspace", subject="workspace files digest", value=None,
                      verified=False, status="error",
                      note=f"{type(exc).__name__}: {exc}")


def report_scope(report_path: str | Path | None) -> dict:
    """验收报告哈希：原始报告字节 SHA-256，与执行 pin.report_hash 同口径。"""
    if report_path is None or not Path(report_path).is_file():
        return _scope("report", subject="T-ACC acceptance_report.json bytes",
                      value=None, verified=False, status="not_recorded",
                      note="尚未产生或提供可核对的验收报告")
    raw = Path(report_path).read_bytes()
    return _scope("report", subject="T-ACC acceptance_report.json bytes",
                  value=hashlib.sha256(raw).hexdigest(), verified=True,
                  algorithm="sha256-raw-bytes-v1", note=f"bytes={len(raw)}")


def _hash_scopes(spec: dict, *, workspace: str | Path | None = None,
                 report_path: str | Path | None = None) -> dict:
    return {
        "spec": spec_scope(spec),
        "acceptance": acceptance_scope(spec),
        "workspace": workspace_scope(workspace),
        "report": report_scope(report_path),
    }


def _write(root: Path, payload: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "import_provenance.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _unverified_sources(payload: dict, scopes: dict) -> list[str]:
    items = []
    if payload.get("snapshot_ref_placeholder", True):
        items.append("snapshot_ref")
    if payload.get("review_ref_placeholder", True):
        items.append("review_ref")
    for name, row in scopes.items():
        if not row.get("verified"):
            items.append(f"hash_scope:{name}")
    return sorted(set(items))


def record_import(directory: str | Path, spec: dict, raw: bytes | str | None, *,
                  source: str = "entry2_import",
                  workspace: str | Path | None = None,
                  report_path: str | Path | None = None) -> dict:
    root = Path(directory)
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    elif isinstance(raw, bytes):
        raw_bytes = raw
    else:
        raw_bytes = json.dumps(spec, ensure_ascii=False, sort_keys=True).encode("utf-8")
    snapshot_ref = spec.get("snapshot_ref") if isinstance(spec.get("snapshot_ref"), dict) else {}
    review_ref = spec.get("review_ref") if isinstance(spec.get("review_ref"), dict) else {}
    snapshot_placeholder = _placeholder_hash(snapshot_ref.get("hash"))
    review_placeholder = _placeholder_hash(review_ref.get("hash"))
    scopes = _hash_scopes(spec, workspace=workspace, report_path=report_path)
    payload = {
        "schema_version": 2,
        "hash_scope_schema": HASH_SCOPE_SCHEMA,
        "source": source,
        "recorded_at": _recorded_at(),
        "input_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "input_bytes": len(raw_bytes),
        "spec_id": spec.get("spec_id"),
        "spec_version": spec.get("version"),
        "spec_hash": spec.get("hash"),
        "snapshot_ref": snapshot_ref,
        "review_ref": review_ref,
        "snapshot_ref_placeholder": snapshot_placeholder,
        "review_ref_placeholder": review_placeholder,
        "upstream_evidence_verified": not (snapshot_placeholder or review_placeholder),
        "hash_scopes": scopes,
    }
    payload["unverified_sources"] = _unverified_sources(payload, scopes)
    payload["provenance_status"] = ("verified" if not payload["unverified_sources"]
                                    else "legacy_unverified")
    _write(root, payload)
    return payload


def update_verification_scopes(directory: str | Path, *, workspace: str | Path | None,
                               report_path: str | Path | None) -> dict:
    """验收后补充 workspace/report 哈希；缺失的历史 scope 明确标记不可核验。"""
    root = Path(directory)
    path = root / "import_provenance.json"
    payload: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, ValueError):
            payload = {}
    scopes = dict(payload.get("hash_scopes") or {})
    if not isinstance(scopes.get("spec"), dict):
        scopes["spec"] = _scope(
            "spec", subject="spec body excluding derived metadata", value=None,
            declared=payload.get("spec_hash"), matches_declared=None, verified=False,
            status="legacy_unverified",
            note="历史记录缺少导入规格正文作用域，禁止事后回填伪造批准")
    if not isinstance(scopes.get("acceptance"), dict):
        scopes["acceptance"] = _scope(
            "acceptance", subject="spec.acceptance matrix", value=None,
            declared=None, verified=False, status="legacy_unverified",
            note="历史记录缺少验收矩阵作用域，保留不可核验标记")
    scopes["workspace"] = workspace_scope(workspace)
    scopes["report"] = report_scope(report_path)
    payload.update({
        "schema_version": max(2, int(payload.get("schema_version") or 1)),
        "hash_scope_schema": HASH_SCOPE_SCHEMA,
        "hash_scopes": scopes,
        "updated_at": _recorded_at(),
    })
    payload["unverified_sources"] = _unverified_sources(payload, scopes)
    payload["provenance_status"] = ("verified" if not payload["unverified_sources"]
                                    else "legacy_unverified")
    _write(root, payload)
    return payload
