"""File boundaries shared by assembly, G1 and T-ACC snapshots."""
import hashlib
import json
import os
import re
from uuid import uuid4
from pathlib import Path

CACHE_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__",
              ".pytest_cache", ".mypy_cache", ".ruff_cache"}
RUNTIME_DB_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
                       ".sqlite-wal", ".sqlite-shm", ".sqlite3-wal", ".sqlite3-shm"}
ROOT_RUNTIME = {"events.jsonl", "event_stream_example.json", "runtime_state.json",
                "decisions.jsonl", "delivery.json", "summary.json", "replay",
                "artifacts", "attempts", "changes", "change-packets", "reviews",
                "saves", "archive", "requirements", "import_provenance.json",
                "project_files.json"}
STANDARD_PRODUCT_FILES = {
    "README.md", "manifest.json", "app_manifest.json", "scaffold_contract.json",
    "requirements.txt", "requirements.lock", "tests/t_acc_cases.json", "spec.json",
}


def excluded(relative: Path) -> bool:
    if (CACHE_DIRS.intersection(relative.parts)
            or relative.suffix.lower() in {".pyc", ".pyo"} | RUNTIME_DB_SUFFIXES):
        return True
    if relative.parts[0] in ROOT_RUNTIME:
        return True
    if (len(relative.parts) >= 2 and relative.parts[0] == "data"
            and relative.suffix.lower() in {".json", ".jsonl"} | RUNTIME_DB_SUFFIXES):
        return True
    if (len(relative.parts) == 1 and relative.suffix == ".png"
            and relative.name.startswith("task_flow")):
        return True
    return (len(relative.parts) == 1 and relative.name.startswith("plan")
            and relative.suffix in {".md", ".json"})


def allowed_product_files(contract: dict) -> set[str]:
    allowed = set(STANDARD_PRODUCT_FILES)
    for module in contract.get("modules") or []:
        if not isinstance(module, dict):
            continue
        if module.get("scope_kind") in {"package", "asset_bundle"}:
            allowed.update(module["owned_paths"])
            allowed.update(module.get("test_paths", []))
        for key in ("file_path", "file", "path", "test_file"):
            value = module.get(key)
            if isinstance(value, str) and value.strip():
                allowed.add(Path(value.strip()).as_posix())
        for value in module.get("additional_files") or []:
            if isinstance(value, str) and value.strip():
                allowed.add(Path(value.strip()).as_posix())
    assembly = contract.get("assembly") if isinstance(contract.get("assembly"), dict) else {}
    for key in ("entry_file", "entrypoint", "integration_test_file", "manifest_path"):
        value = assembly.get(key)
        if isinstance(value, str) and value.strip():
            allowed.add(Path(value.strip()).as_posix())
    entry = contract.get("entrypoint")
    if isinstance(entry, str) and entry.strip():
        allowed.add(Path(entry.strip()).as_posix())
    for directory in contract.get("directories") or []:
        if isinstance(directory, str) and directory.strip():
            allowed.add(f"{Path(directory.strip()).as_posix()}/__init__.py")
    test_dir = (contract.get("testing") or {}).get("test_dir") if isinstance(
        contract.get("testing"), dict) else None
    if isinstance(test_dir, str) and test_dir.strip():
        allowed.add(f"{Path(test_dir.strip()).as_posix()}/__init__.py")
    return allowed


def is_allowed_product_file(relative: str | Path, contract: dict) -> bool:
    value = Path(relative).as_posix()
    if value in allowed_product_files(contract):
        return True
    if re.fullmatch(r"spec(?:\.v\d+)?\.json", value):
        return True
    return False


def _spec_declared_paths(root: Path) -> set[str]:
    """收集冻结 spec.json 中显式声明的 write_paths 与 deliverables.files 路径。"""
    spec_path = root / "spec.json"
    if not spec_path.is_file():
        return set()
    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return set()
    if not isinstance(spec, dict):
        return set()
    declared: set[str] = set()
    raw_paths: list[str] = []
    for mod in spec.get("modules") or []:
        if isinstance(mod, dict):
            for p in mod.get("write_paths") or []:
                if isinstance(p, str):
                    raw_paths.append(p)
    for container in (spec.get("deliverables"), (spec.get("delivery_contract") or {}).get("deliverables")):
        if isinstance(container, dict):
            for key in ("files", "required", "optional", "pages", "assets"):
                for item in container.get(key) or []:
                    if isinstance(item, dict) and isinstance(item.get("path"), str):
                        raw_paths.append(item["path"])
                    elif isinstance(item, str):
                        raw_paths.append(item)
    import file_scope
    for raw in raw_paths:
        text = raw.strip().replace("\\", "/")
        if not text or any(ch in text for ch in "*?<>|"):
            continue
        is_dir = text.endswith("/")
        try:
            norm = file_scope.normalize(text)
        except ValueError:
            continue
        declared.add(norm)
        if is_dir and norm:
            declared.add(norm + "/")
    return declared


def _matches_declared(posix_path: str, declared: set[str]) -> bool:
    if posix_path in declared:
        return True
    return any(entry.endswith("/") and posix_path.startswith(entry) for entry in declared)


def canonical_product_files(root: str | Path, contract: dict) -> list[str]:
    root = Path(root).resolve()
    extra_allowed = _spec_declared_paths(root)
    rows = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if excluded(relative):
            continue
        if not is_allowed_product_file(relative, contract) and not _matches_declared(relative.as_posix(), extra_allowed):
            continue
        rows.append(relative.as_posix())
    return rows


def unexpected_product_files(root: str | Path, contract: dict) -> list[str]:
    root = Path(root).resolve()
    extra_allowed = _spec_declared_paths(root)
    rows = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if excluded(relative):
            continue
        if not is_allowed_product_file(relative, contract) and not _matches_declared(relative.as_posix(), extra_allowed):
            rows.append(relative.as_posix())
    return rows


def snapshot_ignore(root: Path):
    def ignore(directory, names):
        parent = Path(directory).relative_to(root)
        return {name for name in names if excluded(parent / name)}
    return ignore


_METADATA = ("app_manifest.json", "manifest.json")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def _publish(path, raw, *, exclusive=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(uuid4().hex + ".tmp")
    try:
        tmp.write_bytes(raw)
        if exclusive:
            os.link(tmp, path)
        else:
            from win_process import replace_with_retry
            replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _inventory(root, revision):
    import file_scope
    from execution_contract import digest, CONTROL

    paths = []
    for folder, dirs, files in os.walk(root, onerror=_raise_scan_error):
        parent = Path(folder).relative_to(root)
        for name in list(dirs):
            rel = parent / name
            if excluded(rel) or rel.parts[0] in CONTROL:
                dirs.remove(name)
            else:
                file_scope.check_fs_structural_conflict(root, rel.as_posix() + "/.inventory-probe")
        for name in files:
            rel = parent / name
            if rel.as_posix() == "project_files.json" or (
                    not excluded(rel) and rel.parts[0] not in CONTROL):
                paths.append(rel.as_posix())
    file_scope.check_fs_structural_conflict(root, paths)
    rows = []
    for name in sorted(paths):
        raw = (root / name).read_bytes()
        rows.append(dict(path=name, sha256=_sha(raw), size=len(raw)))
    metadata = {row["path"]: row["sha256"] for row in rows if row["path"] in _METADATA}
    if len(metadata) != 2:
        raise ValueError("MISSING_DELIVERY_METADATA")
    return dict(inventory_revision=revision, files=rows, metadata_sha256=digest(metadata),
                product_payload_sha256=digest([r for r in rows if r["path"] not in _METADATA]))


def _raise_scan_error(error):
    raise error


def seal_inventory(root, control):
    from scaffold_contract import require_valid
    root, control = Path(root).resolve(), Path(control).resolve()
    if control.is_relative_to(root):
        raise ValueError("INVENTORY_MUST_BE_EXTERNAL")
    revisions = [int(p.stem.split("-r")[1]) for p in control.glob("inventory-r*.json")]
    revision = max(revisions, default=0) + 1
    inventory = _inventory(root, revision)
    require_valid(inventory, "sealed-inventory.schema.json", "inventory")
    path = control / f"inventory-r{revision}.json"
    _publish(path, _encoded(inventory), exclusive=True)
    return path


def prepare_verification_transition(root, control, *, verified_at):
    import assembly
    from execution_contract import digest

    root = Path(root).resolve()
    inventory_path = seal_inventory(root, control)
    raw = inventory_path.read_bytes()
    inventory = json.loads(raw)
    before = {r["path"]: r["sha256"] for r in inventory["files"] if r["path"] in _METADATA}
    app, manifest = [json.loads((root / name).read_bytes()) for name in _METADATA]
    if app.get("stage") not in ("draft", "verified") or not verified_at:
        raise ValueError("INVALID_VERIFICATION_STAGE")
    app = assembly._manifest_document(app, verified=True, acceptance_report_path=None,
                                      verified_at=verified_at)
    app["verification"]["notes"] = "T-ACC 验收通过，报告保存在本次验收的控制区。"
    app_bytes = _encoded(app)
    entries = [r for r in manifest["files"] if r["path"] == "app_manifest.json"]
    if len(entries) != 1 or entries[0]["sha256"] != before["app_manifest.json"]:
        raise ValueError("STALE_G1_MANIFEST")
    entries[0].update(sha256=_sha(app_bytes), size=len(app_bytes))
    targets = dict(zip(_METADATA, (app, manifest)))
    after = {name: _sha(_encoded(value)) for name, value in targets.items()}
    intent = dict(verified_at=verified_at, inventory_revision=inventory["inventory_revision"],
                  sealed_inventory_sha256=_sha(raw), product_payload_sha256=inventory["product_payload_sha256"],
                  before=before, after=after, before_metadata_sha256=digest(before),
                  after_metadata_sha256=digest(after), targets=targets)
    path = inventory_path.parent / inventory_path.stem / "verification_transition_intent.json"
    _publish(path, _encoded(intent), exclusive=True)
    return {str(inventory_path): _sha(raw), str(path): _sha(_encoded(intent))}


def recover_verification_transition(root, pin):
    """Only after T-ACC passes. Handle either write order and already completed retries."""
    from execution_contract import digest

    root = Path(root).resolve()
    if len(pin) != 2:
        raise ValueError("INVALID_TRANSITION_PIN")
    records = {}
    for name, expected in pin.items():
        path = Path(name)
        raw = path.read_bytes()
        if path.resolve().is_relative_to(root) or _sha(raw) != expected:
            raise ValueError("TRANSITION_PIN_MISMATCH")
        records[path.name] = json.loads(raw)
    intent = records["verification_transition_intent.json"]
    revision = intent["inventory_revision"]
    inventory = records[f"inventory-r{revision}.json"]
    current = _inventory(root, revision)
    if (current["product_payload_sha256"] != inventory["product_payload_sha256"]
            or inventory["product_payload_sha256"] != intent["product_payload_sha256"]
            or inventory["metadata_sha256"] != digest(intent["before"])):
        raise ValueError("SEALED_INVENTORY_MISMATCH")
    pending = []
    for name in _METADATA:
        actual = _sha((root / name).read_bytes())
        target = _encoded(intent["targets"][name])
        if _sha(target) != intent["after"][name]:
            raise ValueError("TRANSITION_TARGET_MISMATCH")
        if actual == intent["after"][name]:
            continue
        if actual != intent["before"][name]:
            raise ValueError("UNEXPECTED_METADATA")
        pending.append((name, target))
    for name, target in pending:
        _publish(root / name, target)
    final = _inventory(root, revision)
    if (final["metadata_sha256"] != intent["after_metadata_sha256"]
            or final["product_payload_sha256"] != intent["product_payload_sha256"]):
        raise ValueError("VERIFICATION_TRANSITION_FAILED")
    return intent
