"""T-ACC 执行管道：建工作区沙箱，调成员 6 的 scripts/run_t_acc.py，看退出码落盘报告。

.venv、依赖安装、G1、覆盖率与防放水都由 run_t_acc.py 内部处理；
本模块只负责沙箱生命周期、子进程调用、报告落盘和返修轮次计数。
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from acceptance_check import REPORT_NAME, run_acceptance
from manifest_probe import _copy_sandbox

MAX_T_ACC_REPAIR_ROUNDS = 2


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def resolve_runner() -> Path | None:
    """优先用环境变量 T_ACC_RUNNER，否则找仓库 scripts/run_t_acc.py。"""
    configured = os.environ.get("T_ACC_RUNNER", "").strip()
    if configured:
        path = Path(configured)
        return path if path.is_file() else None
    candidate = _repo_root() / "scripts" / "run_t_acc.py"
    return candidate if candidate.is_file() else None


def _load_report(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run_t_acc(out_dir, spec_path=None, timeout: int = 600) -> dict:
    """跑 T-ACC 管道。runner 缺失时降级为内置轻量检查，不伪造通过。"""
    out_dir = Path(out_dir)
    runner = resolve_runner()
    if runner is None:
        report = run_acceptance(out_dir)
        report["runner"] = "missing"
        report["repair_rounds_max"] = MAX_T_ACC_REPAIR_ROUNDS
        (out_dir / REPORT_NAME).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    sandbox = _copy_sandbox(out_dir)
    report_path = out_dir / REPORT_NAME
    spec = Path(spec_path) if spec_path else out_dir / "spec.json"
    command = [sys.executable, str(runner), "--workspace", str(sandbox),
               "--out", str(report_path)]
    if spec.is_file():
        command.extend(["--spec", str(spec)])
    started = time.perf_counter()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        completed = subprocess.run(
            command, cwd=str(runner.parent.parent), capture_output=True,
            stdin=subprocess.DEVNULL, timeout=timeout, env=env)
        exit_code = int(completed.returncode)
        stdout_tail = completed.stdout.decode("utf-8", "replace")[-2000:]
        stderr_tail = completed.stderr.decode("utf-8", "replace")[-2000:]
    except subprocess.TimeoutExpired:
        exit_code, stdout_tail = -1, ""
        stderr_tail = f"TIMEOUT after {timeout}s"
    except OSError as exc:
        exit_code, stdout_tail = -1, ""
        stderr_tail = f"START_FAILED: {exc}"
    finally:
        shutil.rmtree(sandbox.parent, ignore_errors=True)

    report = _load_report(report_path)
    if report is None:
        # 成员 6 脚本异常退出且没写报告时，落一份最小报告，保留现场。
        report = {"schema": "ideaflow-t-acc-pipeline/v1", "layers": {}}
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    report["status"] = "passed" if exit_code == 0 else "failed"
    report["runner"] = str(runner)
    report["command"] = " ".join(command)
    report["exit_code"] = exit_code
    report["stdout_tail"] = stdout_tail
    report["stderr_tail"] = stderr_tail
    report["duration_ms"] = max(0, int((time.perf_counter() - started) * 1000))
    report["repair_rounds_max"] = MAX_T_ACC_REPAIR_ROUNDS
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    return report
