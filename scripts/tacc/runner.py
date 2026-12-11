"""T-ACC runner: execute one case and return machine-readable evidence."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
UNIT_PROBE = REPO_ROOT / "scripts" / "tacc" / "unittest_probe.py"
FRAMEWORK_EXPECTED = {"exit_code"}
EXTERNAL_EXPECTED = {"stdout", "stderr", "exit_code"}


def _tail(text: str, limit: int = 4000) -> str:
    return text[-limit:] if len(text) > limit else text


def _env(workspace: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _assertion_problem(case: dict[str, Any]) -> str:
    expected = case.get("expected") or {}
    allowed = EXTERNAL_EXPECTED if case["level"] == "external" else FRAMEWORK_EXPECTED
    unsupported = sorted(set(expected) - allowed)
    if unsupported:
        return f"不支持的断言字段：{', '.join(unsupported)}"
    return ""


def _external_command(case: dict[str, Any], python: str) -> tuple[list[str], str]:
    execution = case.get("execution")
    if not isinstance(execution, dict):
        raise ValueError("external case 缺少 execution 描述")
    command = execution.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(part, str) for part in command):
        raise ValueError("external case.execution.command 必须是非空字符串数组")
    argv = [python if part == "python" else part for part in command]
    stdin = execution.get("stdin") or ""
    return argv, str(stdin)


def _compare_expected(expected: dict[str, Any], *, stdout: str, stderr: str,
                      exit_code: int) -> list[str]:
    problems: list[str] = []
    if "stdout" in expected and stdout != expected["stdout"]:
        problems.append(f"stdout 期望 {expected['stdout']!r}，实际 {stdout!r}")
    if "stderr" in expected and stderr != expected["stderr"]:
        problems.append(f"stderr 期望 {expected['stderr']!r}，实际 {stderr!r}")
    if "exit_code" in expected and exit_code != expected["exit_code"]:
        problems.append(f"exit_code 期望 {expected['exit_code']}，实际 {exit_code}")
    return problems


def _run_unittest(case: dict[str, Any], workspace: Path, python: str) -> dict[str, Any]:
    handle, result_name = tempfile.mkstemp(prefix="tacc-unit-", suffix=".json")
    os.close(handle)
    result_path = Path(result_name)
    command = [python, str(UNIT_PROBE), str(result_path), str(case["test_ref"])]
    try:
        completed = subprocess.run(
            command, cwd=workspace, env=_env(workspace), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=float(case["timeout_seconds"]),
        )
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        return {
            "command": " ".join(command), "exit_code": completed.returncode,
            "stdout_tail": _tail(completed.stdout or ""),
            "stderr_tail": _tail(completed.stderr or ""),
            "machine_result": payload,
            "resolved_test_ids": list(payload.get("executed") or []),
        }
    finally:
        result_path.unlink(missing_ok=True)


def _run_pytest(case: dict[str, Any], workspace: Path, python: str) -> dict[str, Any]:
    command = [python, "-m", "pytest", "-q", str(case["test_ref"])]
    completed = subprocess.run(
        command, cwd=workspace, env=_env(workspace), capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=float(case["timeout_seconds"]),
    )
    return {
        "command": " ".join(command), "exit_code": completed.returncode,
        "stdout_tail": _tail(completed.stdout or ""),
        "stderr_tail": _tail(completed.stderr or ""),
        "machine_result": {},
        "resolved_test_ids": [str(case["test_ref"])],
    }


def run_case(case: dict[str, Any], workspace: str | Path, *,
             python: str | None = None) -> dict[str, Any]:
    root = Path(workspace).resolve()
    interpreter = python or sys.executable
    started = time.perf_counter()
    unsupported = _assertion_problem(case)
    if unsupported:
        return {
            "case_id": case["case_id"], "status": "error", "code": "ASSERTION_UNSUPPORTED",
            "command": "", "exit_code": None, "duration_ms": 0,
            "stdout_tail": "", "stderr_tail": "", "detail": unsupported,
            "resolved_test_ids": [], "exec_complete": False,
        }
    try:
        if case["level"] == "external":
            argv, stdin = _external_command(case, interpreter)
            completed = subprocess.run(
                argv, cwd=root, env=_env(root), input=stdin, capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=float(case["timeout_seconds"]),
            )
            stdout, stderr = completed.stdout or "", completed.stderr or ""
            problems = _compare_expected(case["expected"], stdout=stdout,
                                         stderr=stderr, exit_code=completed.returncode)
            status = "passed" if not problems else "failed"
            return {
                "case_id": case["case_id"], "status": status,
                "code": "OK" if not problems else "EXPECTED_MISMATCH",
                "command": " ".join(argv), "exit_code": completed.returncode,
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "stdout_tail": _tail(stdout), "stderr_tail": _tail(stderr),
                "detail": "；".join(problems),
                "resolved_test_ids": [str(case["test_ref"])],
                "exec_complete": True,
            }
        outcome = (_run_unittest(case, root, interpreter)
                   if case["framework"] == "unittest"
                   else _run_pytest(case, root, interpreter))
    except subprocess.TimeoutExpired as error:
        return {
            "case_id": case["case_id"], "status": "error", "code": "CASE_TIMEOUT",
            "command": "", "exit_code": None,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "stdout_tail": _tail(str(error.stdout or "")),
            "stderr_tail": _tail(str(error.stderr or "")),
            "detail": f"超过 {case['timeout_seconds']} 秒",
            "resolved_test_ids": [], "exec_complete": False,
        }
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return {
            "case_id": case["case_id"], "status": "error", "code": "CASE_EXEC_ERROR",
            "command": "", "exit_code": None,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "stdout_tail": "", "stderr_tail": "", "detail": str(error),
            "resolved_test_ids": [], "exec_complete": False,
        }

    machine = outcome.get("machine_result") or {}
    executed = list(outcome.get("resolved_test_ids") or [])
    skipped = list(machine.get("skipped") or [])
    failures = list(machine.get("failures") or [])
    errors = list(machine.get("errors") or [])
    subtest_failures = list(machine.get("subtest_failures") or [])
    expected_failures = list(machine.get("expected_failures") or [])
    unexpected_successes = list(machine.get("unexpected_successes") or [])
    if case["framework"] == "unittest":
        if not executed or str(case["test_ref"]) not in executed:
            status, code, detail = "error", "TEST_NOT_EXECUTED", "测试未被实际执行"
        elif skipped:
            status, code, detail = "skipped", "TEST_SKIPPED", "必需测试被跳过"
        elif unexpected_successes:
            status, code, detail = "error", "UNEXPECTED_SUCCESS", "预期失败的测试意外通过"
        elif expected_failures:
            status, code, detail = "error", "EXPECTED_FAILURE", "测试被标记为预期失败，不能计入通过"
        elif subtest_failures:
            status, code, detail = "failed", "SUBTEST_FAILED", "子测试断言失败"
        elif failures or errors:
            status, code, detail = "failed", "TEST_FAILED", "测试失败或报错"
        else:
            status, code, detail = "passed", "OK", ""
    else:
        text = (outcome.get("stdout_tail") or "") + (outcome.get("stderr_tail") or "")
        exit_code = outcome.get("exit_code")
        if exit_code == 5:
            status, code, detail = "error", "TEST_NOT_EXECUTED", "pytest 未收集到测试"
        elif exit_code == 0 and "skipped" in text and "passed" not in text:
            status, code, detail = "skipped", "TEST_SKIPPED", "必需测试被跳过"
        elif exit_code == 0:
            status, code, detail = "passed", "OK", ""
        else:
            status, code, detail = "failed", "TEST_FAILED", f"pytest 退出码 {exit_code}"
    return {
        "case_id": case["case_id"], "status": status, "code": code,
        "command": outcome["command"], "exit_code": outcome["exit_code"],
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "stdout_tail": outcome.get("stdout_tail") or "",
        "stderr_tail": outcome.get("stderr_tail") or "",
        "detail": detail, "machine_result": machine,
        "resolved_test_ids": executed,
        "exec_complete": (bool(executed) and not skipped
                          and not expected_failures and not unexpected_successes),
    }


def run_cases(cases: list[dict[str, Any]], workspace: str | Path, *,
              python: str | None = None) -> list[dict[str, Any]]:
    return [run_case(case, workspace, python=python) for case in cases]
