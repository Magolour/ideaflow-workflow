"""Deterministic functional checks for runnable project deliverables.

This tool is intentionally independent from G1/G2:
  - G1/G2 answer "does it run / is the package the same bytes";
  - functional_check answers "does the delivered behaviour match the case".

Supported step types (v1):
  cli      run a command in the project, assert exit code / stdout / stderr
  command  run a command (e.g. eval/arith_check.py) and assert its output
  finite   evaluate a batch of expressions and require every result is finite

Unknown step types are configuration errors, never silently skipped.
No LLM is involved in execution or verdicts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import venv
from datetime import datetime
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "artifacts"
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__"}
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36})")
MAX_CAPTURE = 200_000
MAX_ENTRIES = 10_000
MAX_UNCOMPRESSED = 300 * 1024 * 1024
HTTP_TIMEOUT = 10
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def _hidden_windows_kwargs(*, new_group: bool = False) -> dict:
    if os.name != "nt":
        return {"start_new_session": True} if new_group else {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": flags, "startupinfo": info}


class ConfigError(Exception):
    """Bad project config, case file or attempt id: exit code 2."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _zip_unsafe(name: str) -> str | None:
    if not isinstance(name, str) or not name or "\\" in name:
        return "空路径或反斜杠路径"
    if name.startswith("/") or any(ord(ch) < 32 for ch in name):
        return "绝对路径或控制字符"
    path = PurePosixPath(name)
    if ".." in path.parts:
        return "路径逃逸"
    if re.match(r"^[A-Za-z]:", name):
        return "Windows 盘符路径"
    if path.name in {".env", ".llm_config.json"}:
        return "凭证文件"
    return None


def extract_zip(archive: Path, dest: Path) -> None:
    import zipfile
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            if len(infos) > MAX_ENTRIES or sum(info.file_size for info in infos) > MAX_UNCOMPRESSED:
                raise ConfigError("ZIP 条目数或解压体积超过上限")
            seen = set()
            for info in infos:
                reason = _zip_unsafe(info.filename)
                key = info.filename.casefold()
                if reason:
                    raise ConfigError(f"ZIP 路径不安全：{info.filename}（{reason}）")
                if key in seen:
                    raise ConfigError(f"ZIP 重复或大小写冲突：{info.filename}")
                seen.add(key)
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ConfigError(f"ZIP 包含符号链接：{info.filename}")
                target = dest / info.filename
                if not target.resolve().is_relative_to(dest.resolve()):
                    raise ConfigError(f"ZIP 解压逃逸：{info.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with zf.open(info) as source, target.open("wb") as handle:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_UNCOMPRESSED:
                            raise ConfigError(f"ZIP 实际解压体积超过上限：{info.filename}")
                        handle.write(chunk)
    except zipfile.BadZipFile as exc:
        raise ConfigError(f"ZIP 无法读取：{exc}") from exc


def project_root(extracted: Path) -> Path:
    entries = list(extracted.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extracted


def load_json(path: Path, label: str) -> dict:
    if not path.is_file():
        raise ConfigError(f"{label} 不存在：{path}")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"{label} 读取失败：{exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{label} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{label} 必须是 JSON 对象")
    return data


def redact(text: str) -> str:
    return SECRET_RE.sub("***redacted***", text)


def redact_obj(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_obj(item) for key, item in value.items()}
    return value


def tail(text: str, limit: int = MAX_CAPTURE) -> str:
    text = redact(text)
    return text if len(text) <= limit else text[-limit:]


def terminate_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, timeout=15, check=False,
                       **_hidden_windows_kwargs())
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            time.sleep(0.1)
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _drain(stream, sink: list, limit: int, state: dict, key: str) -> None:
    total = 0
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            if total < limit:
                sink.append(chunk[: limit - total])
            total += len(chunk)
            if total > limit:
                state[key] = True
    except (OSError, ValueError):
        pass


def run_command(argv: list[str], cwd: Path, env: dict, timeout: float) -> dict:
    started = time.monotonic()
    kwargs = _hidden_windows_kwargs(new_group=True)
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", **kwargs)
    except OSError as exc:
        return {"argv": argv, "exit_code": 125, "exec_status": "spawn_error",
                "stdout": "", "stderr": f"{type(exc).__name__}: {exc}",
                "duration_ms": int((time.monotonic() - started) * 1000)}
    out, err, state = [], [], {}
    threads = [threading.Thread(target=_drain, args=(proc.stdout, out, MAX_CAPTURE, state, "stdout"), daemon=True),
               threading.Thread(target=_drain, args=(proc.stderr, err, MAX_CAPTURE, state, "stderr"), daemon=True)]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        code = 124
        terminate_tree(proc)
    for thread in threads:
        thread.join(timeout=5)
    stdout, stderr = "".join(out), "".join(err)
    exec_status = "ok"
    if timed_out:
        exec_status = "timeout"
        stderr = (stderr + chr(10) + f"TIMEOUT after {timeout}s").strip()
    elif state.get("stdout") or state.get("stderr"):
        exec_status = "output_limit"
    return {"argv": argv, "exit_code": code, "exec_status": exec_status,
            "stdout": tail(stdout), "stderr": tail(stderr),
            "duration_ms": int((time.monotonic() - started) * 1000)}


def clean_env(python: Path) -> dict:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("PYTHON", "PIP_", "CONDA", "VIRTUAL_ENV"))
           and not any(word in key.upper() for word in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))}
    env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull,
               PIP_DISABLE_PIP_VERSION_CHECK="1")
    env["PATH"] = str(Path(python).parent) + os.pathsep + os.defpath
    env["VIRTUAL_ENV"] = str(Path(python).parent.parent)
    return env


def prepare_project(source: Path, workspace: Path) -> tuple[Path, Path, dict]:
    if not source.is_dir():
        raise ConfigError(f"项目目录不存在：{source}")
    target = workspace / "project"
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(*SKIP_DIRS))
    env_dir = workspace / "env"
    try:
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(env_dir)
    except Exception as exc:  # noqa: BLE001 - 建环境失败属于环境错误
        raise ConfigError(f"创建 venv 失败：{exc}") from exc
    python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = clean_env(python)
    env["PYTHONPATH"] = str(target)
    lock = target / "requirements.lock"
    if lock.is_file():
        lines = [line.strip() for line in lock.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        if lines:
            result = run_command([str(python), "-m", "pip", "install", "--no-input",
                                  "--only-binary=:all:", "--no-deps", "-r", str(lock)],
                                 target, env, 180)
            if result["exit_code"] != 0:
                raise ConfigError(f"依赖安装失败：{result['stderr'][-500:]}")
    return target, python, env


def resolve_argv(raw: list, python: Path, project: Path) -> list[str]:
    if not isinstance(raw, list) or not raw or not all(isinstance(item, str) and item for item in raw):
        raise ConfigError("argv 必须是非空字符串数组")
    mapped = []
    for item in raw:
        mapped.append(item.replace("{python}", str(python))
                     .replace("{project}", str(project))
                     .replace("{arith_check}", str(ROOT / "eval" / "arith_check.py")))
    if mapped[0].endswith(".py"):
        mapped = [str(python), *mapped]
    return mapped


def _normalize_lines(text: str) -> str:
    return text.replace("\r\n", "\n")


def assert_step(expect: dict, result: dict) -> list[str]:
    problems = []
    if result.get("status") is not None:
        if "status" in expect and result["status"] != expect["status"]:
            problems.append(f"status 期望 {expect['status']} 实际 {result['status']}")
        if "body_contains" in expect and str(expect["body_contains"]) not in result.get("body", ""):
            problems.append(f"body 未包含 {expect['body_contains']!r}")
        specs = expect.get("json_path")
        if isinstance(specs, dict):
            specs = [specs]
        if isinstance(specs, list):
            for spec in specs:
                if isinstance(spec, dict):
                    problems.extend(check_json_path(result, spec))
                else:
                    problems.append("json_path 必须是对象或对象数组")
        return problems
    code = expect.get("exit_code")
    if isinstance(code, int) and result["exit_code"] != code:
        problems.append(f"exit_code 期望 {code} 实际 {result['exit_code']}")
    elif isinstance(code, dict) and "not" in code and result["exit_code"] == code["not"]:
        problems.append(f"exit_code 不应为 {code['not']}")
    for key in ("stdout", "stderr"):
        if key in expect:
            actual = _normalize_lines(result[key]).rstrip()
            if actual != _normalize_lines(str(expect[key])).rstrip():
                problems.append(f"{key} 期望 {expect[key]!r} 实际 {actual!r}")
        if f"{key}_contains" in expect:
            needle = _normalize_lines(str(expect[f"{key}_contains"]))
            if (needle.rstrip("\n") or needle) in _normalize_lines(result[key]):
                continue
            problems.append(f"{key} 未包含 {expect[f'{key}_contains']!r}")
    return problems


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def render_vars(value, context: dict):
    if isinstance(value, str):
        def replace(match):
            key = match.group(1)
            if key not in context:
                raise ConfigError(f"变量未定义：{key}")
            return str(context[key])
        return re.sub(r"\{\{([A-Za-z0-9_.-]+)\}\}", replace, value)
    if isinstance(value, list):
        return [render_vars(item, context) for item in value]
    if isinstance(value, dict):
        return {key: render_vars(item, context) for key, item in value.items()}
    return value


def json_path(data, path: str):
    current = data
    for token in path.split("."):
        if not token:
            raise ConfigError(f"非法 JSON 路径：{path}")
        index = None
        if token.endswith("]") and "[" in token:
            token, raw_index = token[:-1].split("[", 1)
            if not raw_index.isdigit():
                raise ConfigError(f"非法 JSON 路径：{path}")
            index = int(raw_index)
        if token:
            if not isinstance(current, dict) or token not in current:
                raise ConfigError(f"JSON 路径不存在：{path}")
            current = current[token]
        if index is not None:
            if not isinstance(current, list) or index >= len(current):
                raise ConfigError(f"JSON 数组越界：{path}")
            current = current[index]
    return current


def check_json_path(result: dict, spec: dict) -> list[str]:
    path = spec.get("path")
    if not isinstance(path, str) or not path:
        return ["json_path.path 必填"]
    try:
        actual = json_path(result.get("json"), path)
    except ConfigError as exc:
        return [str(exc)]
    problems = []
    if "equals" in spec:
        if "tolerance" in spec:
            try:
                if abs(float(actual) - float(spec["equals"])) > float(spec["tolerance"]):
                    problems.append(f"{path} 期望 {spec['equals']}±{spec['tolerance']} 实际 {actual!r}")
            except (TypeError, ValueError):
                problems.append(f"{path} 数值容差断言需要数值，实际 {actual!r}")
        elif actual != spec["equals"]:
            problems.append(f"{path} 期望 {spec['equals']!r} 实际 {actual!r}")
    if "regex" in spec:
        if not isinstance(actual, str) or re.search(str(spec["regex"]), actual) is None:
            problems.append(f"{path} 不匹配正则 {spec['regex']!r}，实际 {actual!r}")
    if "contains" in spec:
        if isinstance(actual, str) and str(spec["contains"]) not in actual:
            problems.append(f"{path} 未包含 {spec['contains']!r}")
        elif isinstance(actual, list) and spec["contains"] not in actual:
            problems.append(f"{path} 未包含 {spec['contains']!r}")
    if "length" in spec and (not isinstance(actual, (list, dict, str)) or len(actual) != spec["length"]):
        problems.append(f"{path} 长度期望 {spec['length']} 实际 {actual!r}")
    return problems


def http_request(method: str, url: str, body, headers: dict, timeout: float) -> dict:
    data = None
    request_headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with NO_PROXY.open(request, timeout=timeout) as response:
            raw = response.read(MAX_CAPTURE)
            status, text = int(response.status), raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        text = exc.read(MAX_CAPTURE).decode("utf-8", "replace")
    except (OSError, urllib.error.URLError) as exc:
        return {"exec_status": "request_error", "status": None, "body": "",
                "json": None, "error": f"{type(exc).__name__}: {exc}", "exit_code": None,
                "stdout": "", "stderr": str(exc), "duration_ms": 0}
    parsed = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    return {"exec_status": "ok", "status": status, "body": redact(text),
            "json": redact_obj(parsed), "stdout": "", "stderr": "",
            "exit_code": None, "duration_ms": 0}


def wait_ready(port: int, path: str, timeout: float, status_expected: int = 200) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}{path}"
    deadline = time.monotonic() + timeout
    last = "尚无响应"
    while time.monotonic() < deadline:
        result = http_request("GET", url, None, {}, 2)
        if result["exec_status"] == "ok" and result["status"] == status_expected:
            return True, ""
        last = result.get("error") or f"HTTP {result.get('status')}"
        time.sleep(0.2)
    return False, f"就绪探测失败：{last}"


def start_server(config: dict, project: Path, python: Path, env: dict,
                 evidence: Path, timeout: float):
    argv = resolve_argv(config.get("argv"), python, project)
    port = free_port()
    server_env = dict(env)
    server_env.update(PORT=str(port), IDEAFLOW_PORT=str(port), HOST="127.0.0.1")
    evidence.mkdir(parents=True, exist_ok=True)
    log_path = evidence / "server.log"
    log = log_path.open("w", encoding="utf-8")
    kwargs = _hidden_windows_kwargs(new_group=True)
    try:
        proc = subprocess.Popen(argv, cwd=str(project), env=server_env,
                                stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, **kwargs)
    except OSError as exc:
        log.close()
        return None, 0, f"启动失败：{exc}"
    log.close()
    ready_path = config.get("ready_path", "/health")
    ready, detail = wait_ready(port, ready_path, float(config.get("timeout_seconds", timeout)))
    if not ready:
        terminate_tree(proc)
        return None, port, detail
    return proc, port, ""


def finite_batch(target: Path, count: int, seed: int, timeout: float,
                 python: Path, project: Path, env: dict,
                 generator: str | None = None,
                 generator_function: str = "make_cases",
                 target_function: str = "evaluate") -> dict:
    helper = ROOT / "scripts" / "functional_finite.py"
    checker = Path(generator).resolve() if generator else ROOT / "eval" / "arith_check.py"
    result = run_command([str(python), str(helper), "--target", str(target),
                          "--checker", str(checker),
                          "--generator-function", generator_function,
                          "--target-function", target_function,
                          "--count", str(count), "--seed", str(seed)],
                         project, env, timeout)
    data = {}
    if result["exec_status"] == "ok":
        try:
            data = json.loads(result["stdout"])
        except json.JSONDecodeError:
            result["exec_status"] = "bad_output"
    if data.get("error"):
        result["exec_status"] = "checker_error"
    result.update({"planned": data.get("planned", count),
                   "executed": data.get("executed", 0),
                   "failures": data.get("failures", []),
                   "checked": data.get("executed", 0)})
    if result["exec_status"] == "ok" and result["executed"] != count:
        result["exec_status"] = "incomplete"
    return result


def normalize_cases(case: dict) -> list[dict]:
    version = case.get("schema_version")
    if version == "1.0":
        cases = [case]
    elif version == "1.1" and isinstance(case.get("cases"), list) and case["cases"]:
        cases = case["cases"]
    else:
        raise ConfigError("case.schema_version 必须为 1.0 或 1.1，且 cases 非空")
    seen = set()
    for item in cases:
        if not isinstance(item, dict):
            raise ConfigError("cases 每项必须是对象")
        case_id = item.get("case_id")
        if not isinstance(case_id, str) or not SAFE_ID.fullmatch(case_id):
            raise ConfigError("case.case_id 非法")
        if case_id in seen:
            raise ConfigError(f"case_id 重复：{case_id}")
        seen.add(case_id)
        validate_case(item)
    return cases


def validate_case(case: dict) -> None:
    steps = case.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ConfigError(f"{case.get('case_id')}: steps 必须为非空数组")
    seen = set()
    for step in steps:
        if not isinstance(step, dict):
            raise ConfigError("steps 每项必须是对象")
        step_id = step.get("step_id")
        if not isinstance(step_id, str) or not SAFE_ID.fullmatch(step_id):
            raise ConfigError("step.step_id 非法")
        if step_id in seen:
            raise ConfigError(f"step_id 重复：{step_id}")
        kind = step.get("type")
        if kind not in {"cli", "command", "finite", "project_tests", "http"}:
            raise ConfigError(f"不支持的 step.type：{kind}")
        if kind != "project_tests" and kind != "finite":
            if not isinstance(step.get("expect"), dict) or not step["expect"]:
                raise ConfigError(f"{step_id}: expect 必须是非空对象")
        if kind == "finite":
            if not isinstance(step.get("target"), str) or not step["target"]:
                raise ConfigError(f"{step_id}: finite.target 必填")
            if type(step.get("count")) is not int or step["count"] <= 0:
                raise ConfigError(f"{step_id}: finite.count 必须为正整数")
            if type(step.get("seed")) is not int:
                raise ConfigError(f"{step_id}: finite.seed 必须为整数")
        elif kind == "http":
            if str(step.get("method", "")).upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                raise ConfigError(f"{step_id}: http.method 非法")
            if not isinstance(step.get("path"), str) or not step["path"].startswith("/"):
                raise ConfigError(f"{step_id}: http.path 必须以 / 开头")
        elif kind in {"cli", "command"}:
            resolve_argv(step.get("argv"), Path("python"), Path("."))
        seen.add(step_id)

    ordered = {step["step_id"]: index for index, step in enumerate(steps)}
    for step in steps:
        deps = step.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(item, str) for item in deps):
            raise ConfigError(f"{step['step_id']}: depends_on 必须是字符串数组")
        for dep in deps:
            if dep not in ordered:
                raise ConfigError(f"{step['step_id']}: 依赖不存在：{dep}")
            if ordered[dep] >= ordered[step["step_id"]]:
                raise ConfigError(f"{step['step_id']}: 只能依赖前面的步骤")
        extract = step.get("extract", {})
        if not isinstance(extract, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in extract.items()):
            raise ConfigError(f"{step['step_id']}: extract 必须是 变量名->JSON路径")
    cleanup = case.get("cleanup", [])
    if not isinstance(cleanup, list):
        raise ConfigError("cleanup 必须是数组")
    for step in cleanup:
        if not isinstance(step, dict) or not isinstance(step.get("step_id"), str):
            raise ConfigError("cleanup 每步必须有 step_id")
        if step.get("type") not in {"cli", "command", "http"}:
            raise ConfigError("cleanup 只支持 cli/command/http")
    server = case.get("server")
    if server is not None:
        if not isinstance(server, dict):
            raise ConfigError("server 必须是对象")
        resolve_argv(server.get("argv"), Path("python"), Path("."))
        if not isinstance(server.get("ready_path", "/health"), str):
            raise ConfigError("server.ready_path 必须是字符串")


def run_project_tests(project: Path, python: Path, env: dict,
                      evidence: Path, timeout: float, framework: str) -> dict:
    if framework == "pytest":
        report = evidence / "pytest.xml"
        result = run_command([str(python), "-m", "pytest", "-q", "--junitxml", str(report)],
                             project, env, timeout)
        if result["exec_status"] != "ok":
            return result
        if "No module named pytest" in result["stderr"]:
            result["exec_status"] = "missing_framework"
            return result
        if not report.is_file():
            result["exec_status"] = "bad_output"
            return result
        try:
            root = ET.parse(report).getroot()
            suite = root if root.tag == "testsuite" else root.find("testsuite")
            result.update({"tests": int(suite.get("tests", 0)),
                           "failures": int(suite.get("failures", 0)) + int(suite.get("errors", 0)),
                           "errors": 0,
                           "skipped": int(suite.get("skipped", 0))})
        except (ET.ParseError, AttributeError, ValueError):
            result["exec_status"] = "bad_output"
        return result

    tests_dir = project / "tests"
    if tests_dir.is_dir() and any(tests_dir.rglob("test*.py")):
        args = ["discover", "-s", "tests", "-t", "."]
    elif any(project.glob("test*.py")):
        args = ["discover", "-s", ".", "-p", "test*.py"]
    else:
        return {"exec_status": "no_tests", "tests": 0, "failures": 0, "errors": 0,
                "skipped": 0, "exit_code": None, "stdout": "", "stderr": "",
                "duration_ms": 0}
    result_path = evidence / "unittest_report.json"
    result = run_command([str(python), str(ROOT / "scripts" / "ci_unittest.py"),
                          str(result_path), *args], project, env, timeout)
    if result["exec_status"] != "ok":
        return result
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        result["exec_status"] = "bad_output"
        return result
    result.update({"tests": data.get("tests", 0), "failures": data.get("failures", 0),
                   "errors": data.get("errors", 0), "skipped": data.get("skipped", 0),
                   "loader_errors": data.get("loader_errors", [])})
    return result


def step_execute(step: dict, project: Path, python: Path, env: dict,
                 evidence: Path, timeout: float, context: dict,
                 base_url: str | None = None) -> tuple[str, dict]:
    step_id = step["step_id"]
    kind = step["type"]
    step_dir = evidence / "cases" / step["__case_id"] / step_id
    step_dir.mkdir(parents=True, exist_ok=True)
    if kind == "project_tests":
        result = run_project_tests(project, python, env, step_dir, timeout,
                                   step.get("framework", "unittest"))
        problems = []
        if result["exec_status"] == "no_tests":
            problems.append("项目未提供测试，功能正确性未验证")
            status = "not_verified"
        elif result["exec_status"] in {"missing_framework", "bad_output"}:
            problems.append(f"测试框架不可用或结果不可读：{result['exec_status']}")
            status = "not_verified"
        elif result["exec_status"] != "ok":
            problems.append(f"测试执行未完成：{result['exec_status']}")
            status = "not_verified"
        else:
            if result.get("tests", 0) == 0:
                problems.append("未发现可执行测试")
            for key in ("failures", "errors", "skipped"):
                if result.get(key):
                    problems.append(f"{key}={result[key]}")
            if result.get("loader_errors"):
                problems.append("测试发现错误")
            status = "failed" if problems else "passed"
        (step_dir / "response.json").write_text(
            json.dumps({key: result.get(key) for key in
                        ("tests", "failures", "errors", "skipped", "exit_code", "exec_status")},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        return status, {"step_id": step_id, "type": kind, "status": status,
                        "problems": problems, "exit_code": result.get("exit_code"),
                        "duration_ms": result.get("duration_ms"),
                        "evidence": str(step_dir.relative_to(evidence))}
    if kind == "finite":
        result = finite_batch(project / step["target"], step["count"], step["seed"], timeout,
                              python, project, env,
                              step.get("generator"), step.get("generator_function", "make_cases"),
                              step.get("target_function", "evaluate"))
        result["argv"] = ["finite", step["target"], step["count"], step["seed"]]
        problems = []
        if result.get("exec_status", "ok") != "ok":
            problems.append(f"执行未完成：{result['exec_status']}")
            status = "not_verified"
        elif result["failures"]:
            problems.append(f"{len(result['failures'])} 个非有限/异常结果")
            status = "failed"
        else:
            status = "passed"
    elif kind == "http":
        if not base_url:
            return "not_verified", {"step_id": step_id, "type": kind,
                                    "status": "not_verified",
                                    "problems": ["http 步骤需要 case.server 配置"],
                                    "exit_code": None, "duration_ms": 0,
                                    "evidence": str(step_dir.relative_to(evidence))}
        url = base_url + render_vars(step["path"], context)
        result = http_request(str(step.get("method", "GET")).upper(), url,
                              render_vars(step.get("json"), context),
                              render_vars(step.get("headers", {}), context), timeout)
        result["exit_code"] = None
        if result["exec_status"] != "ok":
            problems = [result.get("error", "请求失败")]
            status = "not_verified"
        else:
            problems = assert_step(step["expect"], result)
            status = "failed" if problems else "passed"
    else:
        argv = resolve_argv(render_vars(step["argv"], context), python, project)
        result = run_command(argv, project, env, float(step.get("timeout_seconds", timeout)))
        result["argv"] = argv
        if result["exec_status"] != "ok":
            problems = [f"执行未完成：{result['exec_status']}"]
            status = "not_verified"
        else:
            problems = assert_step(render_vars(step["expect"], context), result)
            status = "failed" if problems else "passed"

    if status == "passed" and step.get("extract"):
        source = result.get("json")
        if source is None and result.get("stdout"):
            try:
                source = json.loads(result["stdout"])
            except json.JSONDecodeError:
                source = None
        for name, path in step["extract"].items():
            try:
                context[name] = json_path(source, path)
            except ConfigError as exc:
                status = "failed"
                problems.append(f"extract {name}: {exc}")
    (step_dir / "request.json").write_text(
        json.dumps({"argv": result.get("argv"), "type": kind, "path": step.get("path")},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    (step_dir / "response.json").write_text(
        json.dumps({key: result.get(key) for key in
                    ("exit_code", "exec_status", "status", "body", "json",
                     "stdout", "stderr", "duration_ms", "checked", "failures")},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return status, {"step_id": step_id, "type": kind, "status": status,
                    "problems": problems, "exit_code": result.get("exit_code"),
                    "duration_ms": result.get("duration_ms"),
                    "evidence": str(step_dir.relative_to(evidence))}


def execute_case(case: dict, project: Path, python: Path, env: dict,
                 evidence: Path, timeout: float, deadline: float) -> dict:
    case_id = case["case_id"]
    server = case.get("server")
    proc, base_url, server_error = None, None, ""
    if server:
        proc, port, server_error = start_server(server, project, python, env,
                                                evidence / "cases" / case_id, timeout)
        if port:
            base_url = f"http://127.0.0.1:{port}"
    context, statuses, results = {}, {}, []
    try:
        for step in case["steps"]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = "not_verified"
                result = {"step_id": step["step_id"], "type": step["type"],
                          "status": status, "problems": ["总超时已耗尽"], "exit_code": None,
                          "duration_ms": 0, "evidence": ""}
            else:
                blocked = [dep for dep in step.get("depends_on", [])
                           if statuses.get(dep) != "passed"]
                if blocked:
                    status = "not_verified"
                    result = {"step_id": step["step_id"], "type": step["type"],
                              "status": status, "problems": [f"依赖未通过：{', '.join(blocked)}"],
                              "exit_code": None, "duration_ms": 0, "evidence": ""}
                elif server_error:
                    status = "not_verified"
                    result = {"step_id": step["step_id"], "type": step["type"],
                              "status": status, "problems": [server_error],
                              "exit_code": None, "duration_ms": 0, "evidence": ""}
                else:
                    step["__case_id"] = case_id
                    status, result = step_execute(step, project, python, env, evidence,
                                                  min(timeout, remaining), context, base_url)
            results.append(result)
            statuses[step["step_id"]] = status
        for step in case.get("cleanup", []):
            step["__case_id"] = case_id
            status, result = step_execute(step, project, python, env, evidence,
                                          timeout, context, base_url)
            results.append(result)
            statuses[step["step_id"]] = status
    finally:
        if proc is not None:
            terminate_tree(proc)
    status = "passed" if results and all(item["status"] == "passed" for item in results) else "failed"
    return {"case_id": case_id, "title": case.get("title", ""), "status": status,
            "steps": results}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="IdeaFlow 功能测试执行器")
    parser.add_argument("--project", required=True, help="被测工程目录或最终 ZIP")
    parser.add_argument("--case", required=True, help="case JSON 文件")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="证据根目录，默认 artifacts/")
    parser.add_argument("--artifact", help="交付 ZIP 路径；记录并校验其哈希")
    parser.add_argument("--project-id", help="项目标识；默认使用第一个 case_id")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--total-timeout", type=float, default=600.0)
    args = parser.parse_args(argv)

    try:
        if not SAFE_ID.fullmatch(args.attempt_id):
            raise ConfigError("attempt_id 必须是安全的单层目录名")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ConfigError("timeout 必须为有限正数")
        if not math.isfinite(args.total_timeout) or args.total_timeout <= 0:
            raise ConfigError("total-timeout 必须为有限正数")
        case_path = Path(args.case).resolve()
        case_data = load_json(case_path, "case")
        cases = normalize_cases(case_data)
        source = Path(args.project).resolve()
        if source.is_dir():
            source_kind = "dir"
        elif source.is_file() and source.suffix.lower() == ".zip":
            source_kind = "zip"
        else:
            raise ConfigError(f"project 必须是目录或 ZIP：{source}")
        out_root = Path(args.out)
        if not out_root.is_absolute():
            out_root = ROOT / out_root
        artifact_path = Path(args.artifact).resolve() if args.artifact else None
        if artifact_path is not None and not artifact_path.is_file():
            raise ConfigError(f"artifact 不存在：{artifact_path}")
        artifact_sha = sha256_file(artifact_path) if artifact_path else None
        if source_kind == "zip" and artifact_sha and artifact_sha != sha256_file(source):
            raise ConfigError("--artifact 与 --project ZIP 不是同一份字节")
        case_hash = sha256_file(case_path)
        evidence = out_root / args.attempt_id
        evidence.parent.mkdir(parents=True, exist_ok=True)
        try:
            evidence.mkdir(exist_ok=False)
        except FileExistsError as exc:
            raise ConfigError("该 attempt 已有证据目录；重试必须使用新的 attempt_id") from exc
        started_at = now_iso()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    project_hash = ""
    deadline = time.monotonic() + args.total_timeout
    with tempfile.TemporaryDirectory(prefix="functional-") as tmp:
        workspace = Path(tmp) / "work"
        workspace.mkdir()
        try:
            if source_kind == "zip":
                extracted = Path(tmp) / "source"
                extract_zip(source, extracted)
                source_project = project_root(extracted)
                artifact_sha = sha256_file(source)
            else:
                source_project = source
            project_hash = sha256_tree(source_project)
            target, python, env = prepare_project(source_project, workspace)
        except ConfigError as exc:
            report = {"schema_version": "1.0", "run_id": args.run_id,
                      "attempt_id": args.attempt_id,
                      "project_id": args.project_id or cases[0]["case_id"],
                      "project_path": str(source), "source_kind": source_kind,
                      "project_sha256": project_hash, "artifact_sha256": artifact_sha,
                      "case_sha256": case_hash, "platform": sys.platform,
                      "started_at": started_at, "finished_at": now_iso(),
                      "status": "failed", "reason": str(exc), "cases": []}
            (evidence / "functional_report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"environment error: {exc}", file=sys.stderr)
            return 1
        case_results = [execute_case(case, target, python, env, evidence,
                                     args.timeout, deadline) for case in cases]
        status = ("passed" if case_results
                  and all(item["status"] == "passed" for item in case_results) else "failed")
        report = {
            "schema_version": "1.0", "run_id": args.run_id, "attempt_id": args.attempt_id,
            "project_id": args.project_id or cases[0]["case_id"],
            "project_path": str(source), "source_kind": source_kind,
            "project_sha256": project_hash, "artifact_sha256": artifact_sha,
            "case_sha256": case_hash, "platform": sys.platform,
            "started_at": started_at, "finished_at": now_iso(), "status": status,
            "cases": case_results,
        }
        (evidence / "functional_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        tickets = [{"ticket_id": f"FT-{case['case_id']}-{item['step_id']}",
                    "case_id": case["case_id"], "step_id": item["step_id"],
                    "status": "open", "problems": item["problems"],
                    "evidence": item["evidence"]}
                   for case in case_results for item in case["steps"]
                   if item["status"] in {"failed", "not_verified"}]
        (evidence / "repair_tickets.json").write_text(
            json.dumps(tickets, ensure_ascii=False, indent=2), encoding="utf-8")
        summary = chr(10).join([
            f"# Functional check ({len(cases)} cases)",
            "",
            f"- status: **{status}**",
            f"- source: `{source}` ({source_kind})",
            f"- project_sha256: `{project_hash}`",
            f"- artifact_sha256: `{artifact_sha}`",
        ] + [f"- {item['case_id']}: {item['status']}" for item in case_results])
        (evidence / "functional_summary.md").write_text(summary, encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
