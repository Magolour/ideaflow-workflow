"""Adapt the v2 app manifest to the legacy shape consumed by G1."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache"}
PYTHON_SPEC = re.compile(r"(\d+\.\d+)")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _files(project: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted(project.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(project)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        rows.append({
            "path": relative.as_posix(),
            "size": path.stat().st_size,
            "sha256": _sha256(path),
        })
    return rows


def _python_version(manifest: dict[str, Any], actual: str) -> str:
    declared = str((manifest.get("dependencies") or {}).get("runtime") or "")
    match = re.search(r"(>=|<=|==|>|<)?\s*\d+(?:\.\d+)*", declared)
    if match:
        return match.group(0).strip()
    parts = actual.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else actual


def _health_path(health: dict[str, Any]) -> str | None:
    if health.get("mode") != "http_get":
        return None
    url = health.get("url")
    if not isinstance(url, str) or "://" not in url:
        return None
    path = url.split("://", 1)[1]
    path = "/" + path.split("/", 1)[1] if "/" in path else "/"
    return path.split("?", 1)[0].split("#", 1)[0]


def adapt(manifest: dict[str, Any], project: str | Path,
          *, actual_python: str) -> dict[str, Any]:
    """Build the legacy manifest G1 expects, bound to the snapshot bytes."""
    root = Path(project)
    entrypoint = manifest.get("entrypoint") or {}
    health = manifest.get("health_check") or {}
    app_type = str(manifest.get("app_type") or "cli")
    lock = root / "requirements.lock"

    contract = manifest.get("delivery_contract") \
        if isinstance(manifest.get("delivery_contract"), dict) else {}
    static_web = (
        app_type == "web"
        and (str(contract.get("capability") or "") == "static_web"
             or contract.get("allows_backend") is False))
    legacy: dict[str, Any] = {
        "schema_version": "1.0",
        "manifest_id": manifest.get("manifest_id"),
        "app_name": manifest.get("app_name"),
        "spec_id": manifest.get("spec_id"),
        "artifact_type": "static_web" if static_web else app_type,
        "python_version": _python_version(manifest, actual_python),
        "entry": entrypoint.get("path"),
        "run_cmd": entrypoint.get("start_command"),
        "files": _files(root),
        "lock_sha256": _sha256(lock) if lock.is_file() else "",
    }
    if app_type == "web" and not static_web:
        runtime = manifest.get("web_runtime") or {}
        legacy["run_cmd"] = runtime.get("start_command") or legacy["run_cmd"]
        if runtime.get("health_path"):
            legacy["health_path"] = runtime["health_path"]
    if static_web:
        legacy["delivery_mode"] = str(contract.get("delivery") or "")
        legacy["required_artifacts"] = list(contract.get("required_artifacts") or [])
    if health.get("mode") == "cli_smoke":
        legacy["smoke_cmd"] = health.get("command")
        if health.get("expected_stdout_contains"):
            legacy["smoke_expect_stdout"] = health["expected_stdout_contains"]
    path = _health_path(health)
    if path and "health_path" not in legacy:
        legacy["health_path"] = path
    return legacy
