"""T-ACC runner: execute one case and return machine-readable evidence."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
from urllib.parse import unquote, urlsplit
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
ORCHESTRATOR_PY = REPO_ROOT / "modules" / "orchestrator" / "python"
if str(ORCHESTRATOR_PY) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_PY))
from win_process import hidden_process_kwargs, run_managed_tree

import file_scope
import project_adapters
from web_quality_probes import network_options, redact_data


class StaticHTTPAdapter(project_adapters.StaticWebAdapter):
    """Serve only local frontend assets, never the workspace or test metadata."""

    def start(self, workspace, *, contract, **kwargs):
        session = super().start(workspace, contract=contract, **kwargs)
        entry = file_scope.normalize(session.contract["entry"])

        class Assets(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = unquote(urlsplit(self.path).path)
                if path == "/favicon.ico" and not (session.workspace / "favicon.ico").exists():
                    self.send_response(204)
                    self.end_headers()
                    return
                try:
                    name = entry if path == "/" else path.removeprefix("/")
                    target = file_scope.resolve_inside(session.workspace, name)
                    if (Path(name).parts[0] == "tests" or target.suffix.lower() not in {
                            ".html", ".css", ".js", ".mjs", ".svg", ".png", ".jpg", ".jpeg",
                            ".gif", ".ico", ".webp", ".woff", ".woff2", ".ttf", ".avif"}):
                        raise ValueError(name)
                    data = target.read_bytes()
                except (OSError, ValueError):
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Assets)
        session.port = self.server.server_port
        session.url = f"http://127.0.0.1:{session.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        return session

    def health_check(self, session):
        return self._run_page_check(session, {"path": "/" + session.contract["entry"],
                                             "must_contain": ["<"]}, "entry", "web/frontend")

    _run_page_check = project_adapters.WebAdapter._run_page_check

    def _run_browser_check(self, session, check, check_id, target):
        steps = project_adapters.normalize_browser_steps(check)
        if not steps or steps[0].get("action") != "goto":
            steps.insert(0, {"action": "goto"})
        for step in steps:
            if step.get("action") == "goto":
                path = str(step.get("path") or "/")
                if urlsplit(path).scheme or path.startswith(("//", "\\")):
                    raise ValueError("Static browser navigation must be local")
                if path == "/":
                    step["path"] = "/" + session.contract["entry"]
        row = project_adapters.WebAdapter._run_browser_check(
            self, session, {**network_options(check), "steps": steps,
                            **({"_deadline": check["_deadline"]} if "_deadline" in check else {}),
                            "timeout_ms": check.get("timeout_ms"), "fail_on_console_error": True},
            check_id, target)
        errors = (row.get("evidence") or {}).get("console_errors")
        if errors:
            row.update(status="failed", detail="; ".join(errors[:5]))
        return row

    def stop(self, session):
        if session and not session.stopped:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            super().stop(session)


UNIT_PROBE = REPO_ROOT / "scripts" / "tacc" / "unittest_probe.py"
FRAMEWORK_EXPECTED = {"exit_code"}
EXTERNAL_EXPECTED = {"stdout", "stderr", "stdout_contains", "stderr_contains",
                     "stderr_nonempty", "exit_code", "exit_code_nonzero"}
# 执行模型：argv 是每条用例独立进程；stdin_session 是单进程内连续 stdin 会话。
EXECUTION_MODES = ("argv", "stdin_session")
STDIN_SESSION_SUPPORTED = True
STDIN_STEP_ASSERTIONS = {
    "stdout_contains", "stderr_contains", "stdout_equals", "stderr_equals",
    "stdout_nonempty", "stderr_nonempty",
}
STDIN_STEP_KEYS = {"input", "timeout_seconds", *STDIN_STEP_ASSERTIONS}
WEB_EXPECTED = {
    "http": {"status", "json_contains", "json_equals", "list_contains",
             "header_contains", "body_contains"},
    "page": {"status", "contains", "not_contains"},
    "browser": {"status"},
}


def allowed_expected(case: dict[str, Any]) -> set[str]:
    executor = str(case.get("executor") or "cli")
    if executor == "cli":
        return EXTERNAL_EXPECTED if case.get("level") == "external" else FRAMEWORK_EXPECTED
    return WEB_EXPECTED.get(executor, set())


def _tail(text: str, limit: int = 4000) -> str:
    return text[-limit:] if len(text) > limit else text


def _env(workspace: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    result = dict(env) if env else dict(os.environ)
    result.setdefault("PYTHONPATH", str(workspace))
    result["PYTHONIOENCODING"] = "utf-8"
    result["PYTHONUTF8"] = "1"
    result["PYTHONDONTWRITEBYTECODE"] = "1"
    return result


def execution_mode(case: dict[str, Any]) -> str:
    """区分 argv 与 stdin_session；缺省为 argv，兼容既有用例。"""
    execution = case.get("execution")
    if not isinstance(execution, dict):
        return "argv"
    mode = str(execution.get("mode") or "").strip()
    if not mode:
        return "stdin_session" if execution.get("stdin_steps") else "argv"
    return mode


def _stdin_steps_problem(execution: dict[str, Any]) -> str:
    steps = execution.get("stdin_steps")
    if not isinstance(steps, list) or not steps:
        return "stdin_session 用例缺少非空 execution.stdin_steps"
    scope = execution.get("state_scope")
    if scope is not None and str(scope) != "process":
        return f"stdin_session 只支持 state_scope=process，收到 {scope!r}"
    if "eof" in execution and not isinstance(execution["eof"], bool):
        return "execution.eof 必须是布尔值"
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            return f"stdin_steps[{index}] 必须是对象"
        unknown = sorted(set(step) - STDIN_STEP_KEYS)
        if unknown:
            return f"stdin_steps[{index}] 含不支持的字段：{', '.join(unknown)}"
        raw_input = step.get("input")
        if isinstance(raw_input, list):
            if not raw_input or not all(isinstance(item, str) for item in raw_input):
                return f"stdin_steps[{index}].input 必须是非空字符串或字符串数组"
        elif not isinstance(raw_input, str):
            return f"stdin_steps[{index}].input 必须是字符串或字符串数组"
        timeout = step.get("timeout_seconds")
        if timeout is not None and (isinstance(timeout, bool)
                                    or not isinstance(timeout, (int, float))
                                    or timeout <= 0):
            return f"stdin_steps[{index}].timeout_seconds 必须是正数"
        if not (set(step) & STDIN_STEP_ASSERTIONS):
            return f"stdin_steps[{index}] 缺少逐步输出断言"
    return ""


def _assertion_problem(case: dict[str, Any]) -> str:
    expected = case.get("expected") or {}
    executor = str(case.get("executor") or "cli")
    allowed = allowed_expected(case)
    unsupported = sorted(set(expected) - allowed)
    if unsupported:
        return f"不支持的断言字段：{', '.join(unsupported)}"
    if executor == "cli":
        mode = execution_mode(case)
        if mode not in EXECUTION_MODES:
            return f"不支持的 CLI 执行模型：{mode}"
        if mode == "stdin_session":
            if not STDIN_SESSION_SUPPORTED:
                return "执行器未配置 stdin_session 能力"
            execution = case.get("execution")
            if not isinstance(execution, dict) or not isinstance(execution.get("command"), list) \
                    or not execution["command"]:
                return "stdin_session 用例缺少 execution.command"
            if "stdin" in execution and execution["stdin"] not in ("", None):
                return "stdin_session 用例请使用 stdin_steps，不要同时写 execution.stdin"
            return _stdin_steps_problem(execution)
        if case.get("level") == "external":
            if isinstance(case.get("execution"), dict) and case["execution"].get("stdin_steps"):
                return "argv 用例不能携带 stdin_steps"
            if not ({"stdout", "stderr", "stdout_contains", "stderr_contains",
                     "stderr_nonempty"} & set(expected)):
                return "external case 必须断言 stdout 或 stderr，不能只断言退出码"
    elif executor == "http":
        if not expected:
            return "HTTP 用例缺少可观察断言"
    elif executor == "page":
        if not ({"contains", "not_contains"} & set(expected)):
            return "页面用例缺少可观察断言"
    elif executor == "browser":
        steps = (case.get("execution") or {}).get("steps") or []
        if not any(str(step.get("action") or "") in {
                "expect_text", "expect_no_text", "expect_selector", "expect_value",
                "expect_url_contains", "expect_count"} for step in steps if isinstance(step, dict)):
            return "浏览器用例缺少可观察断言步骤"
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


def _stream_matches(actual: str, expected: object) -> bool:
    if not isinstance(expected, str):
        return False
    return actual.replace("\r\n", "\n").rstrip("\n") == expected.replace("\r\n", "\n").rstrip("\n")


def _compare_expected(expected: dict[str, Any], *, stdout: str, stderr: str,
                      exit_code: int) -> list[str]:
    problems: list[str] = []
    if "stdout" in expected and not _stream_matches(stdout, expected["stdout"]):
        problems.append(f"stdout 期望 {expected['stdout']!r}，实际 {stdout!r}")
    if "stderr" in expected and not _stream_matches(stderr, expected["stderr"]):
        problems.append(f"stderr 期望 {expected['stderr']!r}，实际 {stderr!r}")
    token = expected.get("stdout_contains")
    if token is not None and str(token) not in stdout:
        problems.append(f"stdout 应包含 {token!r}，实际 {stdout!r}")
    token = expected.get("stderr_contains")
    if token is not None and str(token) not in stderr:
        problems.append(f"stderr 应包含 {token!r}，实际 {stderr!r}")
    if expected.get("stderr_nonempty") and not stderr.strip():
        problems.append("stderr 不应为空")
    if "exit_code" in expected and exit_code != expected["exit_code"]:
        problems.append(f"exit_code 期望 {expected['exit_code']}，实际 {exit_code}")
    if expected.get("exit_code_nonzero") and exit_code == 0:
        problems.append("exit_code 应非零，实际为 0")
    return problems


def _kill_session(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5, **hidden_process_kwargs())
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except OSError:
            try:
                process.kill()
            except OSError:
                pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def _step_assertions(step: dict[str, Any]) -> dict[str, Any]:
    return {key: step[key] for key in STDIN_STEP_ASSERTIONS if key in step}


def _stdin_expectations_met(assertions: dict[str, Any], stdout: str,
                            stderr: str) -> list[str]:
    """逐步断言：返回尚未满足的断言描述列表。"""
    problems: list[str] = []
    for key, value in assertions.items():
        if key in {"stdout_contains", "stderr_contains"}:
            stream = stdout if key == "stdout_contains" else stderr
            tokens = value if isinstance(value, list) else [value]
            for token in tokens:
                if str(token) not in stream:
                    problems.append(f"{key}={token!r}")
        elif key in {"stdout_equals", "stderr_equals"}:
            stream = stdout if key == "stdout_equals" else stderr
            actual = stream.replace("\r\n", "\n").rstrip("\n")
            expected = str(value).replace("\r\n", "\n").rstrip("\n")
            if actual != expected:
                problems.append(f"{key} 期望 {expected!r}，实际 {actual!r}")
        elif key == "stdout_nonempty" and value and not stdout.strip():
            problems.append("stdout 不应为空")
        elif key == "stderr_nonempty" and value and not stderr.strip():
            problems.append("stderr 不应为空")
    return problems


def _run_stdin_session(case: dict[str, Any], root: Path, interpreter: str,
                       env: dict[str, str] | None, timeout: float,
                       started: float) -> dict[str, Any]:
    """单进程内连续 stdin 输入、共享内存状态与逐步输出断言。"""
    execution = case["execution"]
    argv = [interpreter if part == "python" else part for part in execution["command"]]
    base = {
        "case_id": case["case_id"], "command": " ".join(argv),
        "stdout_tail": "", "stderr_tail": "",
        "resolved_test_ids": [str(case["test_ref"])],
    }
    session_env = _env(root, env)
    session_env["PYTHONUNBUFFERED"] = "1"
    try:
        process = subprocess.Popen(
            argv, cwd=str(root), env=session_env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            **hidden_process_kwargs(new_group=True))
    except OSError as error:
        return {**base, "status": "error", "code": "CASE_EXEC_ERROR", "exit_code": None,
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "detail": f"stdin_session 启动失败：{error}", "exec_complete": False}

    buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    lock = threading.Lock()

    def pump(stream, key: str) -> None:
        try:
            while True:
                chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(1024)
                if not chunk:
                    break
                with lock:
                    buffers[key].extend(chunk)
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=pump, args=(process.stdout, "stdout"), daemon=True),
               threading.Thread(target=pump, args=(process.stderr, "stderr"), daemon=True)]
    for reader in readers:
        reader.start()

    def snapshot(key: str) -> str:
        with lock:
            return bytes(buffers[key]).decode("utf-8", "replace")

    deadline = started + timeout
    step_rows: list[dict[str, Any]] = []
    session_info = {
        "mode": "stdin_session",
        "state_scope": str(execution.get("state_scope") or "process"),
        "eof": bool(execution.get("eof", True)),
    }
    steps = execution.get("stdin_steps") or []

    def finish(status: str, code: str, detail: str, exit_code: int | None,
               *, complete: bool) -> dict[str, Any]:
        return {
            **base, "status": status, "code": code, "exit_code": exit_code,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "stdout_tail": _tail(snapshot("stdout")),
            "stderr_tail": _tail(snapshot("stderr")),
            "detail": detail, "exec_complete": complete,
            "session": {**session_info, "steps": step_rows},
        }

    try:
        for index, step in enumerate(steps):
            raw_input = step["input"]
            lines = raw_input if isinstance(raw_input, list) else [raw_input]
            payload = "".join(line if line.endswith("\n") else line + "\n"
                              for line in lines).encode("utf-8")
            try:
                if process.stdin is None:
                    raise BrokenPipeError("stdin 已关闭")
                process.stdin.write(payload)
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                return finish("failed", "SESSION_EXITED",
                              f"第 {index + 1} 步写入 stdin 时进程已退出（exit={process.poll()}）",
                              process.poll(), complete=False)
            assertions = _step_assertions(step)
            step_timeout = float(step.get("timeout_seconds") or max(1.0, deadline - time.monotonic()))
            step_deadline = min(deadline, time.monotonic() + step_timeout)
            pending: list[str] = []
            while True:
                pending = _stdin_expectations_met(assertions, snapshot("stdout"), snapshot("stderr"))
                if not pending:
                    break
                if process.poll() is not None:
                    # 进程已退出，给读取线程一点时间把剩余输出抽干
                    time.sleep(0.05)
                    pending = _stdin_expectations_met(assertions, snapshot("stdout"),
                                                      snapshot("stderr"))
                    break
                if time.monotonic() >= step_deadline:
                    break
                time.sleep(0.05)
            if pending:
                reason = ("；".join(pending))[:300]
                if process.poll() is not None:
                    step_rows.append({"index": index, "status": "failed",
                                      "detail": f"进程提前退出且未满足断言：{reason}"})
                    return finish("failed", "SESSION_STEP_FAILED",
                                  f"第 {index + 1} 步进程提前退出（exit={process.poll()}），"
                                  f"未满足：{reason}", process.poll(), complete=False)
                step_rows.append({"index": index, "status": "error",
                                  "detail": f"超时未满足：{reason}"})
                _kill_session(process)
                return finish("error", "CASE_TIMEOUT",
                              f"第 {index + 1} 步超过 {step_timeout:g} 秒未满足：{reason}",
                              None, complete=False)
            step_rows.append({"index": index, "status": "passed"})
            if time.monotonic() >= deadline:
                _kill_session(process)
                return finish("error", "CASE_TIMEOUT",
                              f"stdin_session 总预算 {timeout:g} 秒已耗尽", None,
                              complete=False)

        eof = bool(execution.get("eof", True))
        if eof:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except OSError:
                pass
        else:
            _kill_session(process)
        try:
            exit_code = process.wait(timeout=max(0.5, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _kill_session(process)
            return finish("error", "CASE_TIMEOUT",
                          f"stdin_session 关闭输入后 {timeout:g} 秒内未退出", None,
                          complete=False)
        for reader in readers:
            reader.join(timeout=0.5)
        problems = _compare_expected(case.get("expected") or {},
                                     stdout=snapshot("stdout"),
                                     stderr=snapshot("stderr"), exit_code=exit_code)
        if problems:
            return finish("failed", "EXPECTED_MISMATCH", "；".join(problems)[:400],
                          exit_code, complete=True)
        return finish("passed", "OK", "", exit_code, complete=True)
    finally:
        if process.poll() is None:
            _kill_session(process)
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


def _run_unittest(case: dict[str, Any], workspace: Path, python: str,
                  env: dict[str, str] | None = None,
                  timeout: float | None = None) -> dict[str, Any]:
    handle, result_name = tempfile.mkstemp(prefix="tacc-unit-", suffix=".json")
    os.close(handle)
    result_path = Path(result_name)
    command = [python, str(UNIT_PROBE), str(result_path), str(case["test_ref"])]
    try:
        completed = run_managed_tree(
            command, cwd=workspace, env=_env(workspace, env), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=float(timeout or case["timeout_seconds"]),
            **hidden_process_kwargs(),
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


def _run_pytest(case: dict[str, Any], workspace: Path, python: str,
                env: dict[str, str] | None = None,
                timeout: float | None = None) -> dict[str, Any]:
    import xml.etree.ElementTree as ET
    handle, report_name = tempfile.mkstemp(prefix="tacc-pytest-", suffix=".xml")
    os.close(handle)
    report_path = Path(report_name)
    command = [python, "-m", "pytest", "-q", "-o", "junit_family=legacy", "--junitxml", str(report_path),
               str(case["test_ref"])]
    try:
        completed = run_managed_tree(
            command, cwd=workspace, env=_env(workspace, env), capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=float(timeout or case["timeout_seconds"]),
            **hidden_process_kwargs(),
        )
        machine: dict[str, Any] = {}
        if report_path.is_file() and report_path.stat().st_size:
            try:
                root = ET.parse(report_path).getroot()
                suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
                tests = sum(int(s.get("tests", 0)) for s in suites)
                failures = sum(int(s.get("failures", 0)) for s in suites)
                errors = sum(int(s.get("errors", 0)) for s in suites)
                skipped = sum(int(s.get("skipped", 0)) for s in suites)
                executed, sources = [], {}
                for suite in suites:
                    for row in suite.iter("testcase"):
                        classname = row.get("classname") or ""
                        name = row.get("name") or ""
                        if classname and name:
                            executed.append(f"{classname}.{name}")
                            if row.get("file"):
                                source = (workspace / row.get("file")).resolve()
                                sources[executed[-1]] = source.relative_to(workspace.resolve()).as_posix()
                machine = {"tests": tests, "failures": failures, "errors": errors,
                           "skipped": skipped, "executed": executed, "sources": sources}
            except ET.ParseError:
                machine = {}
        return {
            "command": " ".join(command), "exit_code": completed.returncode,
            "stdout_tail": _tail(completed.stdout or ""),
            "stderr_tail": _tail(completed.stderr or ""),
            "machine_result": machine,
            "resolved_test_ids": list(machine.get("executed") or []),
        }
    finally:
        report_path.unlink(missing_ok=True)


def _web_check_from_case(case: dict[str, Any]) -> dict[str, Any]:
    executor = str(case.get("executor") or "")
    execution = case.get("execution") or {}
    expected = case.get("expected") or {}
    check: dict[str, Any] = {"id": case["case_id"], "type": executor}
    if executor == "http":
        check.update({
            "method": str(execution.get("method") or "GET").upper(),
            "path": str(execution.get("path") or "/"),
        })
        for key in ("json", "headers", "timeout"):
            if key in execution:
                check[key] = execution[key]
        reverse = {
            "status": "expect_status", "json_contains": "expect_json_contains",
            "json_equals": "expect_json_equals", "list_contains": "expect_list_contains",
            "header_contains": "expect_header", "body_contains": "expect_body_contains",
        }
        for source, target in reverse.items():
            if source in expected:
                check[target] = expected[source]
    elif executor == "page":
        check["path"] = str(execution.get("path") or "/")
        if "status" in expected:
            check["expect_status"] = expected["status"]
        if expected.get("contains"):
            check["must_contain"] = list(expected["contains"])
        if expected.get("not_contains"):
            check["must_not_contain"] = list(expected["not_contains"])
    else:
        check.update(network_options(execution))
        for key in ("steps", "timeout_ms", "fail_on_console_error"):
            if key in execution:
                check[key] = execution[key]
    return check


def _run_web_case(case: dict[str, Any], workspace: Path, web: dict[str, Any] | None,
                  timeout: float, started: float) -> dict[str, Any]:
    executor = str(case.get("executor") or "")
    test_ref = str(case["test_ref"])
    prefix = f"web:{executor}:"
    command = test_ref if test_ref.startswith(prefix) else f"{prefix}{test_ref}"
    base = {
        "case_id": case["case_id"], "executor": executor,
        "command": command, "exit_code": None,
        "stdout_tail": "", "stderr_tail": "", "resolved_test_ids": [],
        "exec_complete": False,
    }
    if not web or web.get("error"):
        detail = (web or {}).get("error") or "未启动 Web 服务，无法执行 Web 用例"
        return {**base, "status": "error", "code": "WEB_SESSION_UNAVAILABLE",
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "detail": detail}
    adapter = web.get("adapter")
    session = web.get("session")
    check = _web_check_from_case(case)
    if executor == "browser":
        check["_deadline"] = started + timeout
        if web.get("require_real_browser"):
            check.update(fail_on_network_error=True, fail_on_request_failed=True)
    try:
        outcome = redact_data(adapter.run_functional_checks(session, [check]))
    except Exception as error:  # noqa: BLE001 - 执行器异常必须可定位
        return {**base, "status": "error", "code": "WEB_EXEC_ERROR",
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "detail": f"{type(error).__name__}: {error}"}
    row = (outcome.get("checks") or [{}])[0]
    status = row.get("status")
    detail = str(row.get("detail") or outcome.get("detail") or "")
    evidence = {
        "status_code": row.get("status_code"),
        "payload": row.get("payload"),
        "target": row.get("target"),
        "web": row.get("evidence"),
        "blocked_reason": outcome.get("blocked_reason") or "",
    }
    duration = int((time.perf_counter() - started) * 1000)
    if status == "passed":
        return {**base, "status": "passed", "code": "OK", "detail": "",
                "duration_ms": duration, "web_evidence": evidence,
                "resolved_test_ids": [str(case["test_ref"])], "exec_complete": True}
    if status == "blocked":
        return {**base, "status": "error", "code": row.get("code") or "CHECK_BLOCKED",
                "detail": evidence.get("blocked_reason") or detail or "检查被阻塞",
                "duration_ms": duration, "web_evidence": evidence}
    if status == "failed":
        return {**base, "status": "failed",
                "code": str(row.get("code") or "EXPECTED_MISMATCH"),
                "detail": detail or "Web 检查失败", "duration_ms": duration,
                "web_evidence": evidence}
    return {**base, "status": "error",
            "code": str(row.get("code") or "CHECK_NOT_RUN"),
            "detail": detail or "检查未执行", "duration_ms": duration,
            "web_evidence": evidence}


def run_case(case: dict[str, Any], workspace: str | Path, *,
             python: str | None = None, env: dict[str, str] | None = None,
             deadline: float | None = None,
             web: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(workspace).resolve()
    interpreter = python or sys.executable
    started = time.perf_counter()
    timeout = float(case["timeout_seconds"])
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"case_id": case["case_id"], "status": "error",
                    "code": "DEADLINE_EXCEEDED", "command": "", "exit_code": None,
                    "duration_ms": 0, "stdout_tail": "", "stderr_tail": "",
                    "detail": "总预算已耗尽", "resolved_test_ids": [],
                    "exec_complete": False}
        timeout = min(timeout, remaining)
    unsupported = _assertion_problem(case)
    if unsupported:
        return {
            "case_id": case["case_id"], "status": "error", "code": "ASSERTION_UNSUPPORTED",
            "command": "", "exit_code": None, "duration_ms": 0,
            "stdout_tail": "", "stderr_tail": "", "detail": unsupported,
            "resolved_test_ids": [], "exec_complete": False,
        }
    try:
        if str(case.get("executor") or "cli") != "cli":
            return redact_data(_run_web_case(case, root, web, timeout, started))
        if case["level"] == "external":
            if execution_mode(case) == "stdin_session":
                return _run_stdin_session(case, root, interpreter, env, timeout, started)
            argv, stdin = _external_command(case, interpreter)
            completed = run_managed_tree(
                argv, cwd=root, env=_env(root, env), input=stdin, capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=timeout, **hidden_process_kwargs(),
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
        outcome = (_run_unittest(case, root, interpreter, env, timeout)
                   if case["framework"] == "unittest"
                   else _run_pytest(case, root, interpreter, env, timeout))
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
    def _rows(value: Any) -> list[Any]:
        if isinstance(value, list):
            return value
        return [value] if value else []
    skipped = _rows(machine.get("skipped"))
    failures = _rows(machine.get("failures"))
    errors = _rows(machine.get("errors"))
    subtest_failures = _rows(machine.get("subtest_failures"))
    expected_failures = _rows(machine.get("expected_failures"))
    unexpected_successes = _rows(machine.get("unexpected_successes"))
    if case["framework"] == "unittest":
        if not executed or str(case["test_ref"]) not in executed:
            status, code, detail = "error", "TEST_NOT_EXECUTED", "测试未被实际执行"
        elif machine.get("loader_errors"):
            status, code, detail = "error", "TEST_LOAD_ERROR", str(machine["loader_errors"])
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
        elif outcome.get("exit_code") != 0 or machine.get("success") is not True:
            status, code, detail = "error", "TEST_PROBE_FAILED", "Unverified unittest result"
        else:
            status, code, detail = "passed", "OK", ""
    else:
        exit_code = outcome.get("exit_code")
        tests = int(machine.get("tests") or 0)
        failed_count = int(machine.get("failures") or 0) + int(machine.get("errors") or 0)
        skip_count = int(machine.get("skipped") or 0)
        if exit_code == 5 or (machine and tests == 0):
            status, code, detail = "error", "TEST_NOT_EXECUTED", "pytest 未收集到测试"
        elif machine and failed_count:
            status, code, detail = "failed", "TEST_FAILED", f"pytest 失败 {failed_count} 项"
        elif machine and skip_count and skip_count >= tests:
            status, code, detail = "skipped", "TEST_SKIPPED", "必需测试被跳过"
        elif machine and skip_count:
            status, code, detail = "failed", "TEST_SKIPPED", "选择器内部分测试被跳过，不能计为通过"
        elif exit_code == 0 and executed and len(executed) == tests:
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
        "exec_complete": (bool(executed) and status != "error" and not skipped
                          and not expected_failures and not unexpected_successes),
    }


def run_cases(cases: list[dict[str, Any]], workspace: str | Path, *,
              python: str | None = None, env: dict[str, str] | None = None,
              deadline: float | None = None,
              web: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [run_case(case, workspace, python=python, env=env, deadline=deadline, web=web)
            for case in cases]
