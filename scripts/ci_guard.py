"""CI 分组防假绿：漏收集、零用例、失败、跳过都算不通过。

每个分组由 scripts/ci_unittest.py 产出机器可读结果（发现/执行 ID、失败原因），
这里只做判定，不再解析终端文本。

用法：
    python scripts/ci_guard.py                 # 跑全部组
    python scripts/ci_guard.py --group root    # 只跑根仓
    python scripts/ci_guard.py --json artifacts/ci/report.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "ci_unittest.py"
LOG_DIR = ROOT / "artifacts" / "ci"
DEFAULT_TIMEOUT = 1800.0


def _hidden_windows_kwargs() -> dict:
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": flags, "startupinfo": info}


@dataclass(frozen=True)
class Group:
    name: str
    cwd: Path
    args: tuple[str, ...]
    min_tests: int
    expect_suites: tuple[str, ...]


GROUPS: tuple[Group, ...] = (
    Group(
        name="root",
        cwd=ROOT,
        args=("discover", "-s", "tests", "-t", "."),
        min_tests=265,
        expect_suites=("test_contracts", "test_run_t_acc", "test_tacc_core", "test_visualization",
                       "test_orchestrator_v2", "test_codegen", "test_release_gate",
                       "test_api_gaps", "test_run_audit", "test_spec_markdown"),
    ),
    Group(
        name="requirements",
        cwd=ROOT / "modules" / "requirements",
        args=("discover", "-s", "tests", "-t", "."),
        min_tests=247,
        expect_suites=("test_specflow", "test_spec_quality", "test_discussion_panel",
                       "test_audit", "test_human_gate"),
    ),
    Group(
        name="visualization",
        cwd=ROOT,
        args=("tests.test_visualization",),
        min_tests=27,
        expect_suites=("test_visualization",),
    ),
    Group(
        name="orchestrator",
        cwd=ROOT,
        args=("tests.test_orchestrator_v2", "tests.test_codegen", "tests.test_release_gate",
              "tests.test_scheduling", "tests.test_graph"),
        min_tests=80,
        expect_suites=("test_orchestrator_v2", "test_codegen", "test_release_gate",
                       "test_scheduling", "test_graph"),
    ),
)


def evaluate_machine(group: Group, data: dict, returncode: int) -> list[str]:
    """机器结果的唯一判定入口；返回问题清单，空清单代表通过。"""
    discovered = data.get("discovered") or []
    executed = data.get("executed") or []
    count = data.get("tests", 0)
    issues: list[str] = []
    if not count:
        issues.append("零用例：发现流程没有收集到任何测试")
    if count < group.min_tests:
        issues.append(f"用例数下降：{count} < 基线 {group.min_tests}")
    if discovered != executed or len(executed) != count or len(set(executed)) != count:
        issues.append("漏跑或重复执行：实际执行 ID 与发现 ID 不一致")
    missing = [suite for suite in group.expect_suites
               if not any(suite in test for test in executed)]
    if missing:
        issues.append("漏收集：" + ", ".join(missing))
    for key in ("failures", "errors", "skipped", "expected_failures", "unexpected_successes"):
        if data.get(key):
            issues.append(f"{key}={data[key]}")
    if data.get("loader_errors"):
        issues.append("测试发现错误")
    if returncode:
        issues.append(f"非零退出码：{returncode}")
    return issues


def run_group(group: Group, timeout: float = DEFAULT_TIMEOUT) -> dict:
    started = time.time()
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    data: dict = {}
    issues: list[str] = []
    text = ""
    with tempfile.TemporaryDirectory(prefix="ci-result-") as tmp:
        result_path = Path(tmp) / "result.json"
        # Tests create local Git fixtures. Host-injected command-line Git
        # configuration can contain empty values that Windows patch.dict
        # restores as missing variables, leaving GIT_CONFIG_COUNT invalid.
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("GIT_CONFIG_")}
        env.update(PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        # 测试用假 Key 只用于通过 live 配置检查；真正需要负向断言的用例会自行清空环境。
        env.setdefault("AI_API_KEY", "ci-test-key")
        env["PYTHONPATH"] = str(group.cwd)
        try:
            proc = subprocess.run([sys.executable, str(RUNNER), str(result_path), *group.args],
                                  cwd=str(group.cwd), env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout,
                                  **_hidden_windows_kwargs())
            text = (proc.stdout or "") + (proc.stderr or "")
            returncode = proc.returncode
            data = json.loads(result_path.read_text(encoding="utf-8"))
            issues = evaluate_machine(group, data, returncode)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            text = f"运行异常：{type(exc).__name__}: {exc}" + chr(10)
            for output in (getattr(exc, "stdout", None), getattr(exc, "stderr", None)):
                if output:
                    text += output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
            returncode = -1
            issues = ["缺少可信机器结果，禁止使用 stdout 声明放行"]

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{group.name}.txt"
    log_path.write_text(text, encoding="utf-8")
    return {
        "group": group.name,
        "cwd": str(group.cwd),
        "command": " ".join([Path(sys.executable).name, str(RUNNER), *group.args]),
        "tests": data.get("tests", 0),
        "failures": data.get("failures", 0),
        "errors": data.get("errors", 0),
        "skipped": data.get("skipped", 0),
        "min_tests": group.min_tests,
        "exit_code": returncode,
        "status": "failed" if issues else "passed",
        "issues": issues,
        "missing_suites": [suite for suite in group.expect_suites
                           if not any(suite in test for test in (data.get("executed") or []))],
        "discovered": data.get("discovered", []),
        "executed": data.get("executed", []),
        "problems": data.get("problems", []),
        "log": str(log_path.relative_to(ROOT)) if log_path.is_relative_to(ROOT) else str(log_path),
        "started_at": started_at,
        "duration_ms": int((time.time() - started) * 1000),
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001 - 非 TTY 环境可能不支持
            pass
    parser = argparse.ArgumentParser(description="IdeaFlow CI 分组防假绿")
    parser.add_argument("--group", default="all",
                        help="all 或 root/requirements/visualization/orchestrator")
    parser.add_argument("--json", default=None, help="把分组报告写到指定路径")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)

    selected = [group for group in GROUPS
                if args.group == "all" or group.name == args.group]
    if not selected:
        parser.error(f"未知分组：{args.group}")
    if not 0 < args.timeout < float("inf"):
        parser.error("timeout 必须为有限正数")

    results = [run_group(group, timeout=args.timeout) for group in selected]
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "groups": results,
        "status": "failed" if any(item["status"] == "failed" for item in results) else "passed",
    }

    print(f"{'分组':<14}{'用例':>6}{'失败':>6}{'错误':>6}{'跳过':>6}  结论")
    for item in results:
        print(f"{item['group']:<14}{item['tests']:>6}{item['failures']:>6}"
              f"{item['errors']:>6}{item['skipped']:>6}  {item['status']}")
        for issue in item["issues"]:
            print(f"    - {issue}")
        print(f"    日志：{item['log']}")

    if args.json:
        path = Path(args.json)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\nCI 结论：{report['status']}")
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
