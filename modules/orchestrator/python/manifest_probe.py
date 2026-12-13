"""按 app_manifest.json 在临时干净目录做探活，不依赖仓库内文件。"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IGNORE_DIRS = {"__pycache__", ".git", "artifacts", "output", "requirements"}


def load_manifest(out_dir) -> dict | None:
    path = Path(out_dir) / "app_manifest.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"app_manifest.json 无法解析：{exc}") from None
    if not isinstance(data, dict):
        raise ValueError("app_manifest.json 顶层必须是对象")
    return data


def _command_argv(manifest: dict) -> list[str] | None:
    raw = manifest.get("health_check") or manifest.get("start_command")
    if not raw:
        return None
    if isinstance(raw, list):
        argv = [str(item) for item in raw]
    else:
        argv = shlex.split(str(raw), posix=True)
    if not argv:
        return None
    if argv[0] in {"python", "python3", "py"}:
        argv[0] = sys.executable
    return argv


def _manifest_issues(manifest: dict) -> list[str]:
    issues = []
    if not isinstance(manifest.get("product_type"), str) or not manifest.get("product_type").strip():
        issues.append("缺少 product_type")
    if not (manifest.get("health_check") or manifest.get("start_command")):
        issues.append("缺少 health_check / start_command")
    journeys = manifest.get("user_journeys")
    if journeys is not None and not isinstance(journeys, list):
        issues.append("user_journeys 必须是数组")
    return issues


def _copy_sandbox(out_dir: Path) -> Path:
    target = Path(tempfile.mkdtemp(prefix="ideaflow-probe-"))
    shutil.copytree(out_dir, target / "app", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(*IGNORE_DIRS, "*.pyc"))
    return target / "app"


def probe_manifest(out_dir, timeout: int = 30) -> dict:
    """返回 status=missing/invalid/passed/failed 的探活报告。"""
    out_dir = Path(out_dir)
    try:
        manifest = load_manifest(out_dir)
    except ValueError as exc:
        return {"status": "invalid", "issues": [str(exc)]}
    if manifest is None:
        return {"status": "missing", "issues": ["未找到 app_manifest.json"]}
    issues = _manifest_issues(manifest)
    if issues:
        return {"status": "invalid", "issues": issues}

    argv = _command_argv(manifest)
    if argv is None:
        return {"status": "invalid", "issues": ["探活命令为空"]}
    expected = manifest.get("expected_exit_codes") or [0]
    expected = [int(code) for code in expected] if isinstance(expected, list) else [int(expected)]

    sandbox = _copy_sandbox(out_dir)
    started = time.perf_counter()
    stdout = stderr = ""
    exit_code = -1
    try:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        completed = subprocess.run(
            argv, cwd=str(sandbox), capture_output=True,
            stdin=subprocess.DEVNULL, timeout=timeout, env=env)
        exit_code = int(completed.returncode)
        stdout = completed.stdout.decode("utf-8", "replace")
        stderr = completed.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        stderr = f"TIMEOUT after {timeout}s"
    except (OSError, ValueError) as exc:
        stderr = f"START_FAILED: {exc}"
    duration_ms = max(0, int((time.perf_counter() - started) * 1000))
    passed = exit_code in expected
    return {
        "status": "passed" if passed else "failed",
        "command": " ".join(argv),
        "exit_code": exit_code,
        "expected_exit_codes": expected,
        "stdout_tail": stdout[-1000:],
        "stderr_tail": stderr[-1000:],
        "duration_ms": duration_ms,
    }
