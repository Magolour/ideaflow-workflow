"""按 app_manifest.json 在临时干净目录做探活，不依赖仓库内文件。

字段口径对齐 contracts/v2/app-manifest.schema.json：
app_type 是字符串，health_check / functional_check 是含 command 与
expected_exit_codes 的对象，不是顶层字符串命令。
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IGNORE_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules",
               "artifacts", "output", "requirements"}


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


def _block_argv(block) -> list[str] | None:
    """从 health_check/functional_check 对象里取 command。"""
    if not isinstance(block, dict):
        return None
    raw = block.get("command")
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


def _expected_codes(block: dict) -> list[int]:
    expected = block.get("expected_exit_codes")
    if isinstance(expected, list) and expected:
        return [int(code) for code in expected]
    return [0]


def _manifest_issues(manifest: dict) -> list[str]:
    issues = []
    app_type = manifest.get("app_type")
    if not isinstance(app_type, str) or not app_type.strip():
        issues.append("缺少 app_type")
    health = manifest.get("health_check")
    if not isinstance(health, dict):
        issues.append("health_check 必须是含 command / expected_exit_codes 的对象")
    functional = manifest.get("functional_check")
    if functional is not None and not isinstance(functional, dict):
        issues.append("functional_check 必须是含 command / expected_exit_codes 的对象")
    journeys = manifest.get("user_journeys")
    if journeys is not None and not isinstance(journeys, list):
        issues.append("user_journeys 必须是数组")
    return issues


def _copy_sandbox(out_dir: Path, target: Path | None = None) -> Path:
    """复制一份干净工程；传入 target 时复制到 target/app，否则用临时目录。"""
    root = Path(target) if target else Path(tempfile.mkdtemp(prefix="ideaflow-probe-"))
    shutil.copytree(out_dir, root / "app", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(*IGNORE_DIRS, "*.pyc"))
    return root / "app"


def probe_manifest(out_dir, timeout: int = 30) -> dict:
    """返回 status=missing/invalid/passed/failed/skipped 的探活报告。"""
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

    health = manifest.get("health_check") or {}
    argv = _block_argv(health)
    if argv is None:
        # http_get / import_check 形态没有可执行 command，交给 run_t_acc.py 的 G1 处理
        return {"status": "skipped",
                "issues": [f"health_check.mode={health.get('mode')} 无 command，跳过本地探活"]}
    expected = _expected_codes(health)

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
    finally:
        shutil.rmtree(sandbox.parent, ignore_errors=True)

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
