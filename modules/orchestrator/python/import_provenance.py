"""Record the actual imported spec bytes and flag placeholder provenance.

External spec imports are not verified upstream history: the sidecar keeps the
real input hash so later evidence can tell what was imported without faking a
snapshot or review that the source never provided.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path


def _placeholder_hash(value) -> bool:
    if not isinstance(value, str):
        return True
    text = value.removeprefix("sha256:").strip().lower()
    if len(text) != 64:
        return True
    return len(set(text)) <= 2


def record_import(directory: str | Path, spec: dict, raw: bytes | str | None, *,
                  source: str = "entry2_import") -> dict:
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
    payload = {
        "schema_version": 1,
        "source": source,
        "recorded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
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
    }
    root.mkdir(parents=True, exist_ok=True)
    path = root / "import_provenance.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return payload
