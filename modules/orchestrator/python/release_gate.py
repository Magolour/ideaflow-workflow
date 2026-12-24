"""Independent, fail-closed G1/G2 verification of project and release bytes."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import venv
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

from delivery_files import excluded, snapshot_ignore
from win_process import hidden_process_kwargs

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EVIDENCE_ROOT = ROOT / "artifacts"
MAX_UNCOMPRESSED_BYTES = 300 * 1024 * 1024
MAX_ARCHIVE_BYTES = 300 * 1024 * 1024
MAX_ENTRIES = 10000
SECRET_RE = re.compile(rb"(?:sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36}|AIza[0-9A-Za-z_-]{35})")
OPTIONAL_CHECKS = {"docker", "expected_hash"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def _now():
    return datetime.now().astimezone().isoformat()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_text(path, text):
    Path(path).write_text(text, encoding="utf-8")
    return Path(path).name


def _write_json(path, payload):
    return _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _rel(path):
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(Path(path).resolve())


def _check(check_id, name, status, detail="", evidence="", duration_ms=None):
    result = {"id": check_id, "name": name, "status": status}
    if detail:
        result["detail"] = detail
    if evidence:
        result["evidence"] = evidence
    if duration_ms is not None:
        result["duration_ms"] = max(0, int(duration_ms))
    return result


def _evidence_dir(evidence_root, attempt_id):
    if not isinstance(attempt_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", attempt_id):
        raise ValueError("attempt_id 必须是安全的单层目录名")
    if _unsafe_entry(attempt_id):
        raise ValueError("attempt_id 不能使用系统保留名称")
    base = Path(evidence_root) if evidence_root else DEFAULT_EVIDENCE_ROOT
    if not base.is_absolute():
        base = ROOT / base
    base.mkdir(parents=True, exist_ok=True)
    target = base / attempt_id
    if target.is_symlink() or target.resolve().parent != base.resolve():
        raise ValueError("证据目录不能指向根目录之外")
    target.mkdir(exist_ok=True)
    if any(p.name.startswith(("g1-", "g2-", "gate_report")) or p.name == "manifest.json"
           for p in target.iterdir()):
        raise FileExistsError("attempt 已有门禁证据；重试必须使用新的 attempt_id")
    with (target / ".gate-reserved").open("x", encoding="utf-8") as handle:
        handle.write(_now())
    return target.resolve()


def _build_report(gate, *, run_id, attempt_id, target, checks, evidence_dir,
                  started_at, operator, parent_run_id=None):
    passed = bool(checks) and all(
        c["status"] == "passed" or (c["id"] in OPTIONAL_CHECKS and c["status"] == "not_verified")
        for c in checks)
    report = {"gate": gate, "run_id": run_id, "attempt_id": attempt_id,
              "status": "passed" if passed else "failed", "target": target,
              "checks": checks, "evidence_dir": _rel(evidence_dir),
              "started_at": started_at, "finished_at": _now(), "operator": operator}
    if parent_run_id:
        report["parent_run_id"] = parent_run_id
    _write_json(evidence_dir / "gate_report.json", report)
    return report


def _operator(explicit):
    return explicit or os.environ.get("GATE_OPERATOR") or f"human:{getpass.getuser()}"


def _unsafe_entry(name):
    if not isinstance(name, str) or not name or "\\" in name:
        return "空路径或反斜杠路径"
    if name.startswith("/") or any(ord(c) < 32 for c in name):
        return "绝对路径或控制字符"
    parts = name.rstrip("/").split("/")
    for part in parts:
        if part in {"", ".", ".."}:
            return "路径逃逸或非规范路径"
        if any(c in part for c in ':<>"|?*') or part.endswith((" ", ".")):
            return "Windows 非安全路径"
        low = part.casefold()
        if re.fullmatch(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", low):
            return "Windows 保留名称"
        if low in {".venv", "venv", "__pycache__", ".git", ".llm_config.json", ".env"}:
            return "包含凭证文件或本地产物"
        if low.startswith(".env.") and not low.endswith(".example"):
            return "包含环境凭证文件"
    return None


def _scan_secret(name, data):
    for candidate in (data, data.replace(b"\x00", b"")):
        if SECRET_RE.search(candidate):
            return f"{name} 出现明文密钥（内容已隐藏）"
    return None


def _json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"JSON 重复字段：{key}")
            result[key] = value
        return result
    result = json.loads(data, object_pairs_hook=pairs)
    if not isinstance(result, dict):
        raise ValueError("manifest 必须是 JSON 对象")
    return result


def _clean_env(python=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("PYTHON", "PIP_", "CONDA", "VIRTUAL_ENV")) and not any(
            word in k.upper() for word in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))}
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONUNBUFFERED="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
               PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1")
    if python:
        env["PATH"] = str(Path(python).parent) + os.pathsep + os.defpath
        env["VIRTUAL_ENV"] = str(Path(python).parent.parent)
    return env


def _launch_argv(project, manifest, python=None):
    cmd = manifest.get("run_cmd")
    if isinstance(cmd, list) and cmd and all(isinstance(p, str) and p for p in cmd):
        argv = list(cmd)
    elif isinstance(cmd, str) and cmd.strip():
        try:
            argv = shlex.split(cmd, posix=(os.name != "nt"))
        except ValueError as exc:
            return None, str(exc)
        if os.name == "nt":
            argv = [part.strip(chr(34)) for part in argv]
    else:
        return None, "manifest.run_cmd 必须是非空字符串或字符串数组"
    if not argv:
        return None, "空启动命令"
    if argv[0] in {"{python}", "python", "python3", "python.exe", "py"}:
        argv[0] = str(python or sys.executable)
    elif argv[0] not in {"sh", "bash", "cmd", "cmd.exe"}:
        return None, "启动命令须使用 {python}/python 或包内启动脚本的 sh/cmd 入口"
    return argv, "manifest.run_cmd"


def _terminate(proc):
    if proc is None:
        return
    tree = getattr(proc, "_windows_tree", None)
    if tree is not None:
        try:
            if not tree.stop():
                raise OSError("无法确认启动器进程树已退出")
        finally:
            tree.close()
            proc.wait(timeout=5)
        return
    if os.name == "nt":
        if proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=15, check=False,
                           **hidden_process_kwargs())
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
        proc.wait(timeout=5)


def _spawn(argv, cwd, env, log, *, stderr=subprocess.STDOUT):
    if os.name == "nt" and Path(argv[0]).name.lower() in {"cmd", "cmd.exe"}:
        # A batch launcher may exit before its service. Own both before it can spawn.
        modules = str(ROOT / "modules")
        if modules not in sys.path:
            sys.path.insert(0, modules)
        from requirements.ideaflow.cli_process import start_windows_tree
        proc, tree = start_windows_tree(argv, cwd=cwd, env=env, stdout=log, stderr=stderr)
        proc._windows_tree = tree
        return proc
    kwargs = hidden_process_kwargs(new_group=True)
    return subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=log, stderr=stderr, **kwargs)


def _command(argv, cwd, env, log_path, timeout=90, *, stdout=None):
    with log_path.open("w", encoding="utf-8") as log:
        log.write("$ " + json.dumps([str(a) for a in argv], ensure_ascii=False) + chr(10))
        log.flush()
        if stdout is None:
            proc = _spawn(argv, cwd, env, log)
        else:
            proc = _spawn(argv, cwd, env, stdout, stderr=log)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = 124
            log.write(chr(10) + f"TIMEOUT after {timeout}s; terminating" + chr(10))
            log.flush()
        finally:
            _terminate(proc)
        if stdout is not None:
            stdout.seek(0)
            log.write("\n[stdout]\n")
            shutil.copyfileobj(stdout, log)
            stdout.seek(0)
        log.write(chr(10) + f"exit={code}" + chr(10))
    return code


def _port_open(port):
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _pick_port(preferred):
    if preferred is not None:
        if type(preferred) is not int or not 1 <= preferred <= 65535:
            raise ValueError("port 必须为 1..65535")
        if _port_open(preferred):
            raise ValueError(f"端口 {preferred} 已被占用")
        return preferred
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_port_release(port, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _port_open(port):
            return True
        time.sleep(0.1)
    return False


def _probe(url, timeout=2):
    try:
        with NO_PROXY.open(url, timeout=timeout) as response:
            return response.status, response.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code, ""


def _wait_health(url, proc, path, timeout):
    deadline = time.monotonic() + timeout
    payload = {"url": url, "status": None, "error": "尚无响应"}
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            payload["error"] = f"进程提前退出(code={proc.returncode})"
            break
        try:
            status, body = _probe(url, min(2, max(0.01, deadline - time.monotonic())))
            payload.update(status=status, body=body, error=f"HTTP {status}")
            if status == 200:
                time.sleep(0.15)
                if proc.poll() is None:
                    payload.pop("error", None)
                    payload["observed_at"] = _now()
                    _write_json(path, payload)
                    return True, "GET 探活 200，进程仍存活"
                payload["error"] = f"进程提前退出(code={proc.returncode})"
                break
        except (OSError, urllib.error.URLError) as exc:
            payload["error"] = f"{type(exc).__name__}: {exc}"
        time.sleep(0.1)
    payload["observed_at"] = _now()
    _write_json(path, payload)
    return False, payload["error"]


def _python_satisfies(declared, actual):
    if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", declared):
        return actual == declared or (declared.count(".") == 1 and actual.startswith(declared + "."))
    match = re.match(r"\s*(>=|<=|==|>|<)?\s*(\d+(?:\.\d+)*)", str(declared))
    if not match:
        return False
    operator = match.group(1) or "=="
    wanted = tuple(int(part) for part in match.group(2).split("."))
    current = tuple(int(part) for part in re.findall(r"\d+", str(actual)))
    width = max(len(wanted), len(current))
    wanted += (0,) * (width - len(wanted))
    current += (0,) * (width - len(current))
    if operator == ">=":
        return current >= wanted
    if operator == "<=":
        return current <= wanted
    if operator == ">":
        return current > wanted
    if operator == "<":
        return current < wanted
    return current == wanted


def _static_checks(project, manifest, python_version=None):
    checks = []
    version = str(manifest.get("python_version", "")).strip()
    full = python_version or ".".join(map(str, sys.version_info[:3]))
    version_ok = _python_satisfies(version, full)
    checks.append(_check("python_version", "Python 版本与声明一致", "passed" if version_ok else "failed",
                         f"声明 {version}，实际 {full}" + ("" if version_ok else "，不一致")))
    entry = manifest.get("entry")
    argv, reason = _launch_argv(project, manifest)
    layout_ok = isinstance(entry, str) and not _unsafe_entry(entry) and (project / entry).is_file() and argv is not None
    checks.append(_check("layout", "入口与启动方式可定位", "passed" if layout_ok else "failed",
                         reason if layout_ok else f"entry 缺失或不安全，或命令不合法：{reason}"))
    return checks


def _runtime(project, manifest, evidence, timeout, port=None, probe_path=None,
             release=False, static=False, python=None, env=None,
             python_version=None):
    checks = _static_checks(project, manifest, python_version) if static else []
    if static and any(item["status"] != "passed" for item in checks):
        return checks
    full = python_version or (
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")
    if python is not None and env is not None:
        checks.append(_check("environment", "独立环境与锁文件", "passed",
                             f"复用 T-ACC 环境；platform={sys.platform}；Python={full}"))
        checks.extend(_runtime_body(project, manifest, evidence, timeout, port,
                                    probe_path, release, python, env))
        return checks
    with tempfile.TemporaryDirectory(prefix="gate-env-") as tmp:
        local_python = Path(tmp) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(tmp)
        local_env = _clean_env(local_python)
        lock = project / "requirements.lock"
        if not lock.is_file() or sha256_file(lock) != manifest.get("lock_sha256"):
            checks.append(_check("environment", "独立环境与锁文件", "failed", "requirements.lock 缺失或哈希不一致"))
            return checks
        lines = [s.strip() for s in lock.read_text(encoding="utf-8").splitlines() if s.strip() and not s.lstrip().startswith("#")]
        if lines:
            if any(not re.fullmatch(r"[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==[A-Za-z0-9_.+!-]+", line) for line in lines):
                checks.append(_check("environment", "独立环境与锁文件", "failed", "锁文件必须逐行使用 name==version，拒绝路径、URL、安装选项和未锁定版本"))
                return checks
            code = _command([str(local_python), "-m", "pip", "install", "--no-input", "--only-binary=:all:", "--no-deps", "-r", str(lock)], project, local_env, evidence / "g1-install.txt", 180)
            if code:
                checks.append(_check("environment", "独立环境与锁文件", "failed", f"锁定依赖安装失败 exit={code}", "g1-install.txt"))
                return checks
        code = _command([str(local_python), "-m", "pip", "check"], project, local_env, evidence / "g1-env.txt")
        checks.append(_check("environment", "独立环境与锁文件", "passed" if code == 0 else "failed",
                             f"全新 venv；platform={sys.platform}；Python={full}；pip check exit={code}", "g1-env.txt"))
        if code:
            return checks
        checks.extend(_runtime_body(project, manifest, evidence, timeout, port,
                                    probe_path, release, local_python, local_env))
        return checks


def _static_web_body(project, manifest, evidence):
    """离线静态 Web 的 G1 工程检查：入口、离线约束与必需产物。"""
    entry = str(manifest.get("entry") or "")
    entry_path = project / entry if entry else None
    problems = []
    detail_parts = []
    if entry_path is None or not entry_path.is_file():
        problems.append(f"入口不存在：{entry}")
    elif not entry.lower().endswith(".html"):
        problems.append(f"静态 Web 入口不是 HTML：{entry}")
    text = entry_path.read_text(encoding="utf-8", errors="replace") if problems == [] else ""
    if text.strip() == "" and problems == []:
        problems.append("入口文件为空")
    network = re.search(
        r"""(?:src|href|action)\s*=\s*["']https?://|fetch\s*\(\s*["']https?://|"""
        r"""new\s+WebSocket|XMLHttpRequest""", text, re.I)
    if network:
        problems.append(f"存在网络依赖：{network.group(0)[:60]}")
    if str(manifest.get("delivery_mode") or "").lower() == "single_file":
        external = re.search(
            r"""<script[^>]+\bsrc\s*=|"""
            r"""<link[^>]+rel\s*=\s*["']stylesheet["'][^>]*\bhref\s*=""", text, re.I)
        if external:
            problems.append(f"单文件交付不能引用外部资源：{external.group(0)[:60]}")
    for relative in manifest.get("required_artifacts") or []:
        if not (project / str(relative)).is_file():
            problems.append(f"必需产物缺失：{relative}")
    detail_parts.append("离线静态入口与必需产物通过" if not problems else "；".join(problems))
    screenshot = "g1-static-web.txt"
    _write_text(evidence / screenshot, "; ".join(detail_parts))
    return [_check("static_web", "离线静态入口与资源约束",
                   "passed" if not problems else "failed", "；".join(detail_parts), screenshot)]


def _runtime_body(project, manifest, evidence, timeout, port, probe_path, release, python, env):
    checks = []
    if str(manifest.get("artifact_type") or "").lower() == "static_web":
        return _static_web_body(project, manifest, evidence)
    contract = project / "scaffold_contract.json"
    if contract.is_file():
        for module in _json(contract.read_bytes()).get("modules", []):
            if module.get("scope_kind") in {"package", "asset_bundle"}:
                for name in set(module["owned_paths"]) - listed:
                    problems.append(f"{name} missing from manifest")
    base = project / "src" if (project / "src").is_dir() else project
    targets = []
    for file in sorted(base.rglob("*.py")):
        parts = list(file.relative_to(base).with_suffix("").parts)
        if any(p.startswith(".") or p in {"tests", "test", "__pycache__"} for p in parts):
            continue
        if parts[-1] == "__init__":
            parts.pop()
        if parts:
            targets.append(".".join(parts))
    code_text = "import importlib,sys; sys.path.insert(0,sys.argv[1]); [importlib.import_module(n) for n in sys.argv[2:]]; print('import-ok')"
    code = _command([str(python), "-c", code_text, str(base), *targets], project, env, evidence / "g1-import.txt")
    tail = (evidence / "g1-import.txt").read_text(encoding="utf-8", errors="replace")[-1500:]
    checks.append(_check("cross_import", "项目模块导入", "passed" if code == 0 and targets else "failed",
                         f"导入 {len(targets)} 个模块，exit={code}；{tail}", "g1-import.txt"))
    smoke = manifest.get("smoke_cmd")
    cli_mode = str(manifest.get("artifact_type") or "").lower() == "cli" or bool(smoke)
    if cli_mode:
        if not smoke:
            checks.append(_check("cli_smoke", "CLI 冒烟", "failed",
                                 "CLI 项目必须在 manifest 声明 smoke_cmd"))
            return checks
        argv, reason = _launch_argv(project, {"run_cmd": smoke}, python)
        if argv is None:
            checks.append(_check("cli_smoke", "CLI 冒烟", "failed", reason))
            return checks
        expected = str(manifest.get("smoke_expect_stdout") or "").replace("\r\n", "\n")
        expected = expected.rstrip("\n") or expected
        for name, title in (("cli_smoke", "CLI 冒烟"), ("cli_repeat", "CLI 重复执行")):
            with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace",
                                        dir=evidence) as stdout:
                code = _command(argv, project, env, evidence / f"{name}.txt", timeout,
                                stdout=stdout)
                ok = code == 0 and (not expected or expected in stdout.read())
            checks.append(_check(name, title, "passed" if ok else "failed",
                                 f"exit={code}" + ("" if ok else f"；期望输出 {expected!r}"),
                                 f"{name}.txt"))
        return checks
    port = _pick_port(port)
    checks.append(_check("port", "判定端口空闲", "passed", f"端口 {port}"))
    path = probe_path or manifest.get("health_path", "/health")
    if not isinstance(path, str) or not re.fullmatch(r"/(?!/)[^\s#]*", path):
        raise ValueError("health_path 必须是本机绝对路径，不允许 URL、空白或片段")
    url = f"http://127.0.0.1:{port}{path}"
    env.update(PORT=str(port), IDEAFLOW_PORT=str(port), HOST="127.0.0.1")
    argv, _ = _launch_argv(project, manifest, python)
    launches = [("start", argv), ("restart", argv)]
    if release:
        readme = (project / "README.md").read_text(encoding="utf-8")
        readme_argv = None
        for line in readme.splitlines():
            candidate, _ = _launch_argv(project, {"run_cmd": line.strip().removeprefix("$ ")}, python)
            if candidate and candidate[0] == str(python) and candidate[1:] == argv[1:]:
                readme_argv = candidate
                break
        script = "run.bat" if os.name == "nt" else "run.sh"
        script_argv = ([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", script]
                       if os.name == "nt" else ["/bin/sh", script])
        if readme_argv is None and script in readme:
            readme_argv = script_argv
        if readme_argv is None:
            checks.append(_check("readme_execute", "README 命令实测", "failed", "未找到独立命令行；请提供 manifest 对应 Python 命令或本平台启动脚本"))
            return checks
        launches.extend([("readme_execute", readme_argv), ("launcher", script_argv)])
    for index, (name, command) in enumerate(launches):
        # CLI arguments override PORT on services using argparse.
        command = [part.replace("{port}", str(port)) for part in command]
        for i, part in enumerate(command):
            if part == "--port" and i + 1 < len(command) and command[i + 1].isdigit():
                command[i + 1] = str(port)
            elif re.fullmatch(r"--port=\d+", part):
                command[i] = f"--port={port}"
        proc = None
        success = False
        detail = "启动未执行"
        try:
            with (evidence / f"g1-{name}.txt").open("w", encoding="utf-8") as log:
                log.write("$ " + json.dumps(command) + "\n")
                log.flush()
                proc = _spawn(command, project, env, log)
                probe_file = "g1-probe.json" if index == 0 else f"g1-probe-{name}.json"
                success, detail = _wait_health(url, proc, evidence / probe_file, timeout)
        except OSError as exc:
            detail = f"启动失败：{exc}"
        finally:
            _terminate(proc)
            if not _wait_port_release(port):
                success, detail = False, "进程清理失败，端口仍被占用"
        checks.append(_check(name, "隔离启动" if index == 0 else "重启复测", "passed" if success else "failed", detail, f"g1-{name}.txt"))
        if index == 0:
            checks.append(_check("probe", "探活 200", "passed" if success else "failed", detail, "g1-probe.json"))
            if not success:
                checks.append(_check("restart", "重启复测", "failed", "首次启动未通过"))
                break
    return checks


def _verify_project_files(project, manifest, evidence):
    items = manifest.get("files")
    if not isinstance(items, list) or not items:
        _write_text(evidence, "manifest.files 为空，无法绑定项目内容")
        return False, "manifest.files 为空，无法绑定项目内容"
    problems = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            problems.append("非法文件清单项")
            continue
        name = item["path"]
        if _unsafe_entry(name):
            problems.append(f"{name}（非法路径）")
            continue
        path = project / name
        if not path.is_file():
            problems.append(f"{name}（缺失）")
            continue
        if sha256_file(path) != item.get("sha256"):
            problems.append(f"{name}（哈希不一致）")
        if type(item.get("size")) is not int or item["size"] != path.stat().st_size:
            problems.append(f"{name}（大小不一致）")
    listed = {item.get("path") for item in items if isinstance(item, dict)}
    base = project / "src" if (project / "src").is_dir() else project
    for file in sorted(base.rglob("*.py")):
        rel = file.relative_to(project).as_posix()
        if not excluded(file.relative_to(project)) and rel not in listed:
            problems.append(f"{rel}（未写入 manifest）")
    detail = "; ".join(problems[:5]) or "全部项目文件与清单匹配"
    _write_text(evidence, detail)
    return (not problems), detail


def run_g1(project_dir, *, run_id, attempt_id, operator=None, port=None,
           evidence_root=None, timeout=30.0, probe_path=None, parent_run_id=None,
           manifest=None, manifest_path=None, runtime=None):
    started = _now()
    evidence = _evidence_dir(evidence_root, attempt_id)
    project = Path(project_dir).resolve()
    target = {"kind": "project", "path": _rel(project)}
    checks = []
    try:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout 必须为有限正数")
        source = Path(manifest_path) if manifest_path else project / "manifest.json"
        if manifest is None:
            manifest = _json(source.read_bytes())
        if manifest_path:
            target["sha256"] = sha256_file(source)
        _write_json(evidence / "manifest.json", manifest)
        checks.append(_check("manifest", "清单可读", "passed", evidence="manifest.json"))
        hashes_ok, hashes_detail = _verify_project_files(project, manifest, evidence / "g1-manifest-hashes.txt")
        checks.append(_check("manifest_hashes", "项目文件与清单哈希一致",
                             "passed" if hashes_ok else "failed", hashes_detail,
                             "g1-manifest-hashes.txt"))
        context_python = runtime.get("python") if runtime else None
        context_env = runtime.get("env") if runtime else None
        context_version = runtime.get("python_version") if runtime else None
        static = _static_checks(project, manifest, context_version)
        checks.extend(static)
        static_ok = all(item["status"] == "passed" for item in static)
        if not hashes_ok or not static_ok:
            checks.append(_check("execution", "判定完整执行", "failed",
                                 "项目文件或启动前置检查未通过，未执行生成代码"))
        elif runtime:
            checks.extend(_runtime(project, manifest, evidence, timeout, port, probe_path,
                                   python=context_python, env=context_env,
                                   python_version=context_version))
        else:
            with tempfile.TemporaryDirectory(prefix="gate-project-") as tmp:
                isolated = Path(tmp) / "project"
                for file in project.rglob("*"):
                    if file.is_symlink() or (hasattr(file, "is_junction") and file.is_junction()):
                        raise ValueError("项目包含符号链接或目录联接")
                shutil.copytree(project, isolated, ignore=snapshot_ignore(project))
                checks.extend(_runtime(isolated, manifest, evidence, timeout, port, probe_path))
    except Exception as exc:
        checks.append(_check("execution", "判定完整执行", "failed", f"{type(exc).__name__}: {exc}"))
    checks.append(_check("docker", "容器验证", "not_verified", "Docker 实测列 P1，本次未执行"))
    return _build_report("G1", run_id=run_id, attempt_id=attempt_id, target=target,
                         checks=checks, evidence_dir=evidence, started_at=started,
                         operator=_operator(operator), parent_run_id=parent_run_id)


def _zip_index(zf):
    names = [i.filename for i in zf.infolist() if not i.is_dir()]
    tops = {n.split("/", 1)[0] for n in names}
    prefix = next(iter(tops)) + "/" if len(tops) == 1 and all("/" in n for n in names) else ""
    return [n[len(prefix):] for n in names], prefix


def _zip_preflight(zf):
    infos = zf.infolist()
    errors = []
    if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_UNCOMPRESSED_BYTES:
        return ["ZIP 条目数或解压后大小超过上限"]
    seen = set()
    files = set()
    for info in infos:
        name = info.filename
        reason = _unsafe_entry(info.orig_filename) or _unsafe_entry(name)
        key = name.rstrip("/").casefold()
        if key in seen:
            errors.append(f"重复条目或大小写冲突：{name}")
        seen.add(key)
        if not info.is_dir():
            files.add(key)
        mode = stat.S_IFMT(info.external_attr >> 16)
        if mode not in {0, stat.S_IFREG, stat.S_IFDIR}:
            reason = "符号链接或特殊文件"
        if info.flag_bits & 1:
            reason = "加密条目"
        if reason:
            errors.append(f"{name}（{reason}）")
    for name in seen:
        if any(str(parent) in files for parent in PurePosixPath(name).parents if str(parent) != "."):
            errors.append(f"文件/目录冲突：{name}")
    return errors


def _read_member(zf, name, limit):
    info = zf.getinfo(name)
    if info.file_size > limit:
        raise ValueError(f"{name} 超过允许大小 {limit} 字节")
    return zf.read(info)


def _stream_member(zf, info, limit=MAX_UNCOMPRESSED_BYTES):
    digest = hashlib.sha256()
    size = 0
    hit = None
    carry = b""
    with zf.open(info) as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
            if size > limit:
                raise ValueError(f"{info.filename} 实际解压大小超过剩余预算 {limit} 字节")
            if hit is None:
                window = carry + chunk
                if SECRET_RE.search(window) or SECRET_RE.search(window.replace(bytes([0]), b"")):
                    hit = f"{info.filename} 出现明文密钥（内容已隐藏）"
                carry = window[-128:]
    return size, digest.hexdigest(), hit


def _check_git_bundle(zf, prefix, manifest, evidence):
    if not shutil.which("git"):
        _write_text(evidence, "未安装 git，无法验证 Git 历史")
        return "failed", "未安装 git，不能证明 bundle 可独立克隆", evidence.name
    commit = manifest.get("git_commit", "")
    if not isinstance(commit, str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", commit):
        return "failed", "manifest.git_commit 必须是完整提交号", evidence.name
    with tempfile.TemporaryDirectory(prefix="gate-git-") as tmp:
        root = Path(tmp)
        bundle = root / "project.bundle"
        bundle.write_bytes(_read_member(zf, prefix + "project.bundle", 50 * 1024 * 1024))
        env = _clean_env()
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        commands = [
            ["git", "clone", "--bare", str(bundle), str(root / "repo.git")],
            ["git", "--git-dir=" + str(root / "repo.git"), "fsck", "--full"],
            ["git", "--git-dir=" + str(root / "repo.git"), "cat-file", "-t", commit],
        ]
        outputs = []
        for cmd in commands:
            proc = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=60,
                                  **hidden_process_kwargs())
            outputs.append(f"$ {cmd}\nexit={proc.returncode}\n{proc.stdout}\n{proc.stderr}")
            _write_text(evidence, "\n".join(outputs))
            if proc.returncode or (cmd == commands[-1] and proc.stdout.strip() != "commit"):
                return "failed", "bundle 无法独立克隆、历史损坏或提交不一致，见日志", evidence.name
        refs = subprocess.run(["git", "--git-dir=" + str(root / "repo.git"), "for-each-ref",
                               "--points-at", commit, "--format=%(refname)"],
                              cwd=root, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30,
                              **hidden_process_kwargs())
        outputs.append(f"$ git for-each-ref --points-at {commit}" + chr(10)
                       + f"exit={refs.returncode}" + chr(10) + refs.stdout + refs.stderr)
        _write_text(evidence, chr(10).join(outputs))
        if refs.returncode or not refs.stdout.strip():
            return "failed", "提交没有被任何分支或标签引用，无法视为发布提交", evidence.name
        tag = manifest.get("release_tag")
        if tag is not None:
            if (not isinstance(tag, str) or not tag or tag.startswith("-")
                    or not re.fullmatch(r"[A-Za-z0-9._/-]+", tag) or ".." in tag.split("/")):
                return "failed", "manifest.release_tag 不是合法 tag 名称", evidence.name
            proc = subprocess.run(["git", "--git-dir=" + str(root / "repo.git"), "rev-parse",
                                   "refs/tags/" + tag + "^{commit}"], cwd=root, env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=30,
                                  **hidden_process_kwargs())
            outputs.append(f"$ git rev-parse refs/tags/{tag}" + chr(10)
                           + f"exit={proc.returncode}" + chr(10) + proc.stdout + proc.stderr)
            _write_text(evidence, chr(10).join(outputs))
            if proc.returncode or proc.stdout.strip() != commit:
                return "failed", f"发布 tag {tag} 不存在或不指向 manifest 提交", evidence.name
        for item in manifest.get("files", []):
            name = item["path"]
            if name in {"project.bundle", "manifest.json"}:
                continue
            proc = subprocess.run(["git", "--git-dir=" + str(root / "repo.git"), "show", f"{commit}:{name}"],
                                  capture_output=True, timeout=30, env=env,
                                  **hidden_process_kwargs())
            if proc.returncode or sha256_bytes(proc.stdout) != item["sha256"]:
                return "failed", f"Git 提交与包内文件不一致：{name}", evidence.name
    return "passed", "bundle 可独立克隆，完整历史和提交文件与清单一致", evidence.name


def run_g2(zip_path, *, run_id, attempt_id, operator=None, expected_sha256=None,
           evidence_root=None, parent_run_id=None, timeout=30.0):
    started = _now()
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout 必须为有限正数")
    evidence = _evidence_dir(evidence_root, attempt_id)
    archive = Path(zip_path).resolve()
    target = {"kind": "zip", "path": _rel(archive)}
    checks = []
    try:
        if archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError("ZIP 压缩体积超过上限")
        with tempfile.TemporaryDirectory(prefix="gate-zip-") as tmp:
            snapshot = Path(tmp) / "release.zip"
            shutil.copyfile(archive, snapshot)
            digest = sha256_file(snapshot)
            target["sha256"] = digest
            if expected_sha256 is not None:
                if not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha256):
                    raise ValueError("expected_sha256 必须为 64 位十六进制")
                target["expected_sha256"] = expected_sha256.lower()
                checks.append(_check("expected_hash", "下载包与预期哈希一致", "passed" if expected_sha256.lower() == digest else "failed", f"actual={digest}"))
            else:
                checks.append(_check("expected_hash", "下载包与预期哈希一致", "not_verified", "首次判定仅绑定最终 ZIP 字节；交付确认须独立复核下载哈希"))
            with zipfile.ZipFile(snapshot) as zf:
                unsafe = _zip_preflight(zf)
                checks.append(_check("zip_safety", "ZIP 路径与解压资源安全", "failed" if unsafe else "passed", "; ".join(unsafe[:5])))
                if unsafe:
                    raise ValueError("ZIP 安全预检失败，未解压或执行")
                names, prefix = _zip_index(zf)
                entries = []
                hits = []
                consumed = 0
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename[len(prefix):] if prefix else info.filename
                    size, digest_value, hit = _stream_member(
                        zf, info, max(1, MAX_UNCOMPRESSED_BYTES - consumed))
                    consumed += size
                    entries.append({"path": name, "size": size, "sha256": digest_value})
                    if hit:
                        hits.append(hit)
                _write_json(evidence / "g2-entries.txt", entries)
                checks.append(_check("zip_file", "ZIP 可读并记录落盘哈希", "passed", f"sha256={digest}", "g2-entries.txt"))
                if hits:
                    checks = [c for c in checks if c["id"] != "zip_safety"]
                    checks.append(_check("zip_safety", "ZIP 内容安全", "failed", "; ".join(hits[:5])))
                try:
                    manifest = _json(_read_member(zf, prefix + "manifest.json", 2 * 1024 * 1024))
                except (KeyError, ValueError, json.JSONDecodeError) as exc:
                    checks.append(_check("required_files", "包内四件套与清单齐全", "failed",
                                         f"manifest.json 不可读：{exc}"))
                    checks.append(_check("manifest_hashes", "清单逐文件哈希与大小一致",
                                         "failed", "manifest.json 不可读"))
                    raise
                cli_mode = (str(manifest.get("artifact_type") or "").lower() == "cli"
                            or bool(manifest.get("smoke_cmd")))
                required = {"README.md", "requirements.txt", "requirements.lock"}
                if not cli_mode:
                    required |= {"project.bundle", "run.bat", "run.sh"}
                missing = sorted(required - set(names))
                fields = ("python_version", "entry", "run_cmd", "lock_sha256")
                if not cli_mode:
                    fields += ("bundle_version", "git_commit", "created_at")
                for field in fields:
                    if not manifest.get(field):
                        missing.append(f"manifest.{field}")
                entry = manifest.get("entry")
                if not isinstance(entry, str) or _unsafe_entry(entry) or entry not in names:
                    missing.append("entry")
                checks.append(_check("required_files", "包内四件套与清单齐全", "failed" if missing else "passed", "缺少：" + ", ".join(missing) if missing else "必需文件与字段齐全"))
                items = manifest.get("files")
                mismatches = []
                indexed = {i["path"]: i for i in entries}
                listed = set()
                if not isinstance(items, list) or not items:
                    mismatches.append("manifest.files 必须为非空数组")
                else:
                    for item in items:
                        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                            mismatches.append("非法文件清单项")
                            continue
                        name = item["path"]
                        if name in listed or _unsafe_entry(name) or name == "manifest.json":
                            mismatches.append(f"{name}（重复或非法清单路径）")
                        listed.add(name)
                        actual = indexed.get(name)
                        if not actual or item.get("sha256") != actual["sha256"]:
                            mismatches.append(f"{name}（哈希不一致或文件缺失）")
                        if type(item.get("size")) is not int or item["size"] < 0 or not actual or item["size"] != actual["size"]:
                            mismatches.append(f"{name}（大小不一致或未声明）")
                    mismatches.extend(f"{n}（未写入 manifest）" for n in set(names) - listed - {"manifest.json"})
                checks.append(_check("manifest_hashes", "清单逐文件哈希与大小一致", "failed" if mismatches else "passed", "; ".join(mismatches[:5]) or "全部字节匹配", "g2-entries.txt"))
                lock_ok = "requirements.lock" in indexed and manifest.get("lock_sha256") == indexed["requirements.lock"]["sha256"]
                checks.append(_check("lock_hash", "依赖锁文件哈希一致", "passed" if lock_ok else "failed", "requirements.lock 哈希一致" if lock_ok else "锁文件缺失或哈希不一致"))
                readme = (_read_member(zf, prefix + "README.md", 2 * 1024 * 1024).decode("utf-8", "replace")
                          if "README.md" in names else "")
                _write_text(evidence / "g2-readme.txt", readme)
                argv, _ = _launch_argv(Path(tmp), manifest)
                mentioned = bool(argv and isinstance(entry, str) and (entry in readme or "run.bat" in readme or "run.sh" in readme))
                checks.append(_check("readme_run", "README 启动说明", "passed" if mentioned else "failed", "启动入口可定位" if mentioned else "README 缺少声明的启动入口", "g2-readme.txt"))
                if not missing and not mismatches and not hits and "project.bundle" in names:
                    status, detail, log = _check_git_bundle(zf, prefix, manifest, evidence / "g2-bundle.txt")
                    checks.append(_check("git_bundle", "Git 历史独立克隆及文件一致性", status, detail, log))
                elif not cli_mode and "project.bundle" not in names:
                    checks.append(_check("git_bundle", "Git 历史独立克隆及文件一致性",
                                         "failed", "包内缺少 project.bundle"))
                if all(c["status"] != "failed" for c in checks):
                    project = Path(tmp) / "extracted"
                    project.mkdir()
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        name = info.filename[len(prefix):] if prefix else info.filename
                        dest = project / name
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as source, dest.open("wb") as out_handle:
                            shutil.copyfileobj(source, out_handle, length=1024 * 1024)
                    runtime = _runtime(project, manifest, evidence, timeout, release=True, static=True)
                    checks.extend(runtime)
                    checks.append(_check("clean_start", "最终 ZIP 干净环境启动与重启", "passed" if runtime and all(c["status"] == "passed" for c in runtime) else "failed", "实际解压、全新 venv、安装锁定依赖、启动及 HTTP 重启复测，见 g1-* 证据"))
            unchanged = sha256_file(archive) == digest
            checks.append(_check("zip_unchanged", "判定期间最终 ZIP 未变化", "passed" if unchanged else "failed", "最终路径字节复核一致" if unchanged else "ZIP 判定期间被替换，必须重新判定"))
    except Exception as exc:
        checks.append(_check("execution", "判定完整执行", "failed", f"{type(exc).__name__}: {exc}"))
    checks.append(_check("docker", "容器验证", "not_verified", "Docker 实测列 P1，本次未执行"))
    return _build_report("G2", run_id=run_id, attempt_id=attempt_id, target=target,
                         checks=checks, evidence_dir=evidence, started_at=started,
                         operator=_operator(operator), parent_run_id=parent_run_id)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="IdeaFlow G1/G2 独立门禁")
    sub = parser.add_subparsers(dest="gate", required=True)
    for name in ("g1", "g2"):
        p = sub.add_parser(name)
        for option in ("run-id", "attempt-id"):
            p.add_argument("--" + option, required=True)
        for option in ("operator", "parent-run-id", "evidence-root", "json"):
            p.add_argument("--" + option)
        if name == "g1":
            p.add_argument("--project", required=True)
            p.add_argument("--port", type=int)
            p.add_argument("--timeout", type=float, default=30)
            p.add_argument("--probe-path")
        else:
            p.add_argument("--zip", required=True)
            p.add_argument("--expected-sha256")
            p.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    common = {key: getattr(args, key) for key in ("run_id", "attempt_id", "operator", "parent_run_id", "evidence_root")}
    try:
        report = run_g1(args.project, port=args.port, timeout=args.timeout, probe_path=args.probe_path, **common) if args.gate == "g1" else run_g2(args.zip, expected_sha256=args.expected_sha256, timeout=args.timeout, **common)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.json:
        with Path(args.json).open("x", encoding="utf-8") as handle:
            handle.write(text)
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
