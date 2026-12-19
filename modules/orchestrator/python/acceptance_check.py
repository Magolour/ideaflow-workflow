"""T-ACC 降级核验：没有 scripts/run_t_acc.py 时只做行为层与工程层轻量检查。

字段口径与 contracts/v2/app-manifest.schema.json 一致：
functional_check / health_check 是含 command 与 expected_exit_codes 的对象。
"""

import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from manifest_probe import _block_argv, _copy_sandbox, _expected_codes, load_manifest
from scaffold_check import check_scaffold
from win_process import hidden_process_kwargs

REPORT_NAME = "acceptance_report.json"


def _run(argv: list[str], cwd: Path, timeout: int, expected: list[int]) -> dict:
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            argv, cwd=str(cwd), capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
            timeout=timeout, env={**os.environ,
                                  "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            **hidden_process_kwargs())
        code = int(completed.returncode)
        return {
            "status": "passed" if code in expected else "failed",
            "command": " ".join(argv),
            "exit_code": code,
            "stdout_tail": completed.stdout[-1000:],
            "stderr_tail": completed.stderr[-1000:],
            "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        }
    except subprocess.TimeoutExpired:
        return {"status": "failed", "command": " ".join(argv),
                "exit_code": -1, "stderr_tail": f"TIMEOUT after {timeout}s"}
    except (OSError, ValueError) as exc:
        return {"status": "failed", "command": " ".join(argv),
                "exit_code": -1, "stderr_tail": f"START_FAILED: {exc}"}


def _layer(out_dir: Path, key: str, timeout: int) -> dict:
    """从 app_manifest 取对应层命令，在干净沙箱里跑一次。"""
    try:
        manifest = load_manifest(out_dir)
    except ValueError as exc:
        return {"status": "invalid", "issues": [str(exc)]}
    if manifest is None:
        return {"status": "missing", "issues": ["未找到 app_manifest.json"]}
    block = manifest.get(key)
    if not isinstance(block, dict):
        return {"status": "missing", "issues": [f"manifest 缺少 {key} 对象"]}
    argv = _block_argv(block)
    if argv is None:
        return {"status": "skipped", "issues": [f"manifest 未声明 {key}.command"]}
    expected = _expected_codes(block)
    sandbox = _copy_sandbox(out_dir)
    try:
        return _run(argv, sandbox, timeout, expected)
    finally:
        shutil.rmtree(sandbox.parent, ignore_errors=True)


def run_acceptance(out_dir, timeout: int = 60, report_path=None) -> dict:
    """跑轻量核验并落盘；报告位置由调用方决定，默认写回工程目录。"""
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
    target = Path(report_path) if report_path else out_dir / REPORT_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
