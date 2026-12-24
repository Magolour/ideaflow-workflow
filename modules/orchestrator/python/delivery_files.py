"""File boundaries shared by assembly, G1 and T-ACC snapshots."""
import re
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


def canonical_product_files(root: str | Path, contract: dict) -> list[str]:
    root = Path(root).resolve()
    rows = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if excluded(relative):
            continue
        if not is_allowed_product_file(relative, contract):
            continue
        rows.append(relative.as_posix())
    return rows


def unexpected_product_files(root: str | Path, contract: dict) -> list[str]:
    root = Path(root).resolve()
    rows = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if excluded(relative):
            continue
        if not is_allowed_product_file(relative, contract):
            rows.append(relative.as_posix())
    return rows


def snapshot_ignore(root: Path):
    def ignore(directory, names):
        parent = Path(directory).relative_to(root)
        return {name for name in names if excluded(parent / name)}
    return ignore
