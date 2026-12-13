"""T-ACC 自动验收：functional_check 行为层 + G1 工程层 + 轻量体检单。"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from manifest_probe import _copy_sandbox, load_manifest
from scaffold_check import check_scaffold

REPORT_NAME = "acceptance_report.json"


def _argv(raw) -> list[str] | None:
    if isinstance(raw, list):
        argv = [str(item) for item in raw]
    else:
        argv = shlex.split(str(raw or ""), posix=True)
    if not argv:
        return None
    if argv[0] in {"python", "python3", "py"}:
        argv[0] = sys.executable
    return argv


def _run(argv: list[str], cwd: Path, timeout: int, expected: list[int]) -> dict:
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            argv, cwd=str(cwd), capture_output=True, stdin=subprocess.DEVNULL,
            timeout=timeout, env={**os.environ,
                                  "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        code = int(completed.returncode)
        return {
            "status": "passed" if code in expected else "failed",
            "command": " ".join(argv),
            "exit_code": code,
            "stdout_tail": completed.stdout.decode("utf-8", "replace")[-1000:],
            "stderr_tail": completed.stderr.decode("utf-8", "replace")[-1000:],
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        }
    except subprocess.TimeoutExpired:
        return {"status": "failed", "command": " ".join(argv),
                "exit_code": -1, "stderr_tail": f"TIMEOUT after {timeout}s"}
    except (OSError, ValueError) as exc:
        return {"status": "failed", "command": " ".join(argv),
                "exit_code": -1, "stderr_tail": f"START_FAILED: {exc}"}


def _layer(out_dir: Path, key: str, timeout: int) -> dict:
    """从 app_manifest 取命令，在干净沙箱里跑一层检查。"""
    try:
        manifest = load_manifest(out_dir)
    except ValueError as exc:
        return {"status": "invalid", "issues": [str(exc)]}
    if manifest is None:
        return {"status": "missing", "issues": ["未找到 app_manifest.json"]}
    argv = _argv(manifest.get(key))
    if argv is None:
        return {"status": "skipped", "issues": [f"manifest 未声明 {key}"]}
    expected = manifest.get("expected_exit_codes") or [0]
    expected = [int(code) for code in expected] if isinstance(expected, list) else [int(expected)]
    sandbox = _copy_sandbox(out_dir)
    try:
        return _run(argv, sandbox, timeout, expected)
    finally:
        shutil.rmtree(sandbox.parent, ignore_errors=True)


def run_acceptance(out_dir, timeout: int = 60) -> dict:
    """跑 T-ACC：行为层 + 工程层 + AST 核验，写 acceptance_report.json。"""
    out_dir = Path(out_dir)
    functional = _layer(out_dir, "functional_check", timeout)
    health = _layer(out_dir, "health_check", timeout)
    scaffold = check_scaffold(out_dir)

    layers = {"functional": functional, "health": health, "scaffold": scaffold}
    executed = [row for row in layers.values() if row.get("status") in {"passed", "failed"}]
    if not executed:
        status = "skipped"
    else:
        status = "passed" if all(row.get("status") == "passed" for row in executed) else "failed"

    report = {
        "schema": "ideaflow-acceptance/v1",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": status,
        "layers": layers,
    }
    (out_dir / REPORT_NAME).write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
