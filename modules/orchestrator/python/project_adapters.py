"""Project-type adapter boundary shared by profile, assembly and acceptance.

CLI is implemented on top of the existing scaffold/assembly pipeline. The Web
adapter provides the runnable workspace/runtime/verification surface; automatic
Web project generation is enabled only when the generation pipeline calls the
same adapter surface instead of the CLI-only assembly path.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from win_process import hidden_process_kwargs, run_managed_tree
from web_quality_probes import redact_url, redact_sensitive_text, redact_data, network_options


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BROWSER_DRIVER = ROOT / "scripts" / "browser_driver.py"

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

WEB_CHECK_TYPES = {"http", "page", "browser"}
_FLOWCHECK_STATUSES = {"passed", "failed", "blocked", "not_run"}


class UnsupportedProjectType(ValueError):
    def __init__(self, app_type: str, detail: str = "") -> None:
        self.app_type = app_type
        self.code = "UNSUPPORTED_PROJECT_TYPE"
        super().__init__(detail or f"暂不支持项目类型 {app_type}")


def is_trusted_legacy_standard(spec: dict) -> bool:
    """标准旧规格兼容必须同时匹配可信文件与完整正文哈希，不能只看 spec_id。"""
    if not isinstance(spec, dict):
        return False
    spec_id = str(spec.get("spec_id") or "").strip()
    if not spec_id:
        return False
    try:
        import spec_gate
    except Exception:  # pragma: no cover - 兼容独立导入路径
        return False
    stored = str(spec.get("hash") or "").strip()
    if not stored:
        return False
    try:
        computed = spec_gate.spec_body_hash(spec)
    except Exception:
        return False
    if stored.removeprefix("sha256:") != computed:
        return False
    specs_dir = ROOT / "cases" / "specs"
    if not specs_dir.is_dir():
        return False
    for path in specs_dir.glob("*.spec.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if str(data.get("spec_id") or "") != spec_id:
            continue
        try:
            file_hash = spec_gate.spec_body_hash(data)
        except Exception:
            continue
        if stored.removeprefix("sha256:") == file_hash and data.get("hash") == spec.get("hash"):
            return True
    return False


def _legacy_standard_type(spec: dict) -> str:
    spec_id = str(spec.get("spec_id") or "").strip()
    if not spec_id:
        return ""
    trusted = is_trusted_legacy_standard(spec)
    stored = str(spec.get("hash") or "").strip()
    specs_dir = ROOT / "cases" / "specs"
    if not specs_dir.is_dir():
        return ""
    for path in specs_dir.glob("*.spec.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if str(data.get("spec_id") or "") != spec_id:
            continue
        if not trusted:
            try:
                import spec_gate
                file_hash = spec_gate.spec_body_hash(data)
            except Exception:
                file_hash = ""
            # 标准规格副本可能只被改动非身份字段；要求内部存储哈希仍是可信原件，
            # 一旦重算哈希成为新版本就不再享有旧兼容。
            if not (stored and stored == str(data.get("hash") or "")
                    and data.get("hash") == file_hash):
                continue
        paired = path.with_name(path.name.removesuffix(".spec.json") + ".app.json")
        if paired.is_file():
            try:
                return str(json.loads(paired.read_text(encoding="utf-8")).get("app_type") or "cli")
            except (OSError, ValueError):
                return "cli"
        return "cli"
    return ""


# ---------------------------------------------------------------------------
# Workspace preparation
# ---------------------------------------------------------------------------


def _validate_workspace_target(source: str | Path, attempt_dir: str | Path,
                               attempt_root: str | Path | None = None) -> Path:
    src = Path(source).resolve()
    target = Path(attempt_dir).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"工作区源目录不存在：{src}")
    if target == src or target in src.parents or src in target.parents:
        raise ValueError(f"工作区准备越界：目标 {target} 与源 {src} 相同或互相包含")
    root = Path(attempt_root).resolve() if attempt_root is not None else target.parent
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError(f"工作区目标 {target} 不在 attempt 根目录 {root} 内") from error
    if target == root:
        raise ValueError("工作区目标不能等于 attempt 根目录")
    if target.exists():
        if not target.is_dir():
            raise FileExistsError(f"工作区目标不是目录：{target}")
        if any(target.iterdir()):
            raise FileExistsError(f"目标 attempt 目录已存在且非空，拒绝原地覆盖：{target}")
    return target


def new_attempt_dir(attempt_root: str | Path, prefix: str = "attempt") -> Path:
    """Return a fresh, non-existing attempt directory path under ``attempt_root``."""
    root = Path(attempt_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    for index in range(1, 10000):
        candidate = root / f"{prefix}-{index:02d}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"无法在 {root} 下分配新的 attempt 目录")


def _copy_workspace(source: str | Path, attempt_dir: str | Path,
                    attempt_root: str | Path | None = None) -> Path:
    target = _validate_workspace_target(source, attempt_dir, attempt_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    existed_empty = target.exists()
    shutil.copytree(Path(source), target, dirs_exist_ok=existed_empty,
                    ignore=shutil.ignore_patterns("__pycache__", ".git", "*.pyc"))
    return target


# ---------------------------------------------------------------------------
# Adapter base
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProjectAdapter:
    name: str
    supported: bool = True

    def ensure_supported(self, spec: dict) -> None:
        if not self.supported:
            raise UnsupportedProjectType(
                self.name,
                f"项目类型 {self.name} 尚未接入自动生成链路；不会自动退回 CLI 生成链路",
            )

    def validate_profile(self, profile: dict, spec: dict, scaffold: dict) -> None:
        self.ensure_supported(spec)
        if str(profile.get("app_type") or "cli") != "cli":
            raise ValueError(f"CLI 适配器不接受 app_type={profile.get('app_type')!r}")


@dataclass
class WebSession:
    process: subprocess.Popen
    url: str
    port: int
    workspace: Path
    attempt_dir: Path
    logs: deque = field(default_factory=lambda: deque(maxlen=2000))
    stopped: bool = False
    contract: dict = field(default_factory=dict)
    runtime_dir: Path | None = None
    log_path: Path | None = None
    expected_port: int = 0
    exit_code: int | None = None
    health_path: str = "/health"
    process_tree: object | None = None


# ---------------------------------------------------------------------------
# CLI adapter
# ---------------------------------------------------------------------------


class CliAdapter(ProjectAdapter):
    def __init__(self) -> None:
        super().__init__(name="cli", supported=True)

    def validate_contract(self, spec: dict, profile: dict, scaffold: dict) -> None:
        self.validate_profile(profile, spec, scaffold)

    def prepare_workspace(self, source: str | Path, attempt_dir: str | Path, *,
                          attempt_root: str | Path | None = None) -> Path:
        return _copy_workspace(source, attempt_dir, attempt_root)

    def assemble(self, workspace: str | Path, spec: dict, scaffold: dict, profile: dict, *,
                 case_mapping: dict | None = None,
                 created_at: str | None = None) -> dict:
        import assembly
        return assembly.assemble(workspace, spec, scaffold, profile,
                                 case_mapping=case_mapping, created_at=created_at)

    def run_checks(self, workspace: str | Path, manifest: dict, scaffold: dict,
                   profile: dict, *, python: str | None = None) -> dict:
        import assembly
        return assembly.run_checks(workspace, manifest, scaffold, profile, python=python)

    def start(self, workspace: str | Path, *, command: list[str], timeout: float = 30.0,
              env: dict | None = None) -> dict:
        run_env = dict(os.environ)
        if env:
            run_env.update({str(k): str(v) for k, v in env.items()})
        try:
            completed = subprocess.run(command, cwd=str(Path(workspace)), capture_output=True,
                                       text=True, encoding="utf-8", errors="replace",
                                       timeout=timeout, env=run_env,
                                       **hidden_process_kwargs())
            return {"exit_code": completed.returncode, "stdout": completed.stdout,
                    "stderr": completed.stderr, "workspace": str(Path(workspace).resolve())}
        except subprocess.TimeoutExpired:
            return {"exit_code": 124, "stdout": "", "stderr": "timeout",
                    "workspace": str(Path(workspace).resolve())}

    def wait_ready(self, session, timeout: float = 10.0) -> bool:
        return session.get("exit_code") == 0

    def run_functional_checks(self, session, checks=None) -> dict:
        if session is None:
            return {"status": "not_run", "checks": [], "detail": "没有可检查的运行会话"}
        if not checks:
            return {"status": "not_run", "checks": [], "detail": "检查列表为空，未执行任何功能验收"}
        workspace = session.get("workspace") or os.getcwd()
        results: list[dict] = []
        for check in checks:
            if not isinstance(check, dict):
                results.append({"id": "invalid", "status": "failed", "target": "entry",
                                "detail": "检查定义不是对象"})
                continue
            check_id = str(check.get("id") or "cli")
            command = check.get("command") or check.get("argv")
            expected = check.get("expected") if isinstance(check.get("expected"), dict) else {}
            has_assertion = bool(expected) or any(
                key in check for key in ("expect_status", "exit_code", "stdout", "stderr"))
            if not command or not has_assertion:
                results.append({"id": check_id, "status": "failed", "target": "entry",
                                "detail": "CLI 检查缺少 command 或可观察断言"})
                continue
            try:
                completed = subprocess.run(
                    [str(part) for part in command], cwd=workspace, capture_output=True,
                    text=True, encoding="utf-8", errors="replace",
                    timeout=float(check.get("timeout") or 30),
                    env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                    **hidden_process_kwargs())
                problems: list[str] = []
                expect_exit = expected.get("exit_code", check.get("exit_code"))
                if expect_exit is not None and completed.returncode != expect_exit:
                    problems.append(f"退出码 {completed.returncode} != {expect_exit}")
                expect_out = expected.get("stdout", check.get("stdout"))
                if expect_out is not None and str(expect_out).strip() not in completed.stdout:
                    problems.append("stdout 不包含预期输出")
                expect_err = expected.get("stderr", check.get("stderr"))
                if expect_err is not None and str(expect_err).strip() not in completed.stderr:
                    problems.append("stderr 不包含预期输出")
                results.append({
                    "id": check_id, "type": "cli",
                    "status": "failed" if problems else "passed",
                    "target": "entry", "detail": "；".join(problems),
                    "exit_code": completed.returncode,
                    "stdout": completed.stdout, "stderr": completed.stderr,
                })
            except subprocess.TimeoutExpired:
                results.append({"id": check_id, "type": "cli", "status": "failed",
                                "target": "entry", "detail": "检查超时"})
        return {"status": _aggregate_status(results), "checks": results}

    def collect_evidence(self, session, results) -> dict:
        return {"session": session, "results": results}

    def resolve_repair_targets(self, failures: list[dict]) -> list[str]:
        targets: list[str] = []
        for failure in failures or []:
            if not isinstance(failure, dict):
                continue
            if failure.get("status") not in {"failed", "blocked", "error"}:
                continue
            target = failure.get("repair_target") or failure.get("target") or "entry"
            if target not in targets:
                targets.append(target)
        return targets

    def stop(self, session) -> None:
        return None


# ---------------------------------------------------------------------------
# Web contract, probes and browser driver
# ---------------------------------------------------------------------------


def _is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in LOOPBACK_HOSTS


def _opener_for(url: str) -> urllib.request.OpenerDirector:
    if _is_loopback(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _port_in_use(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
            return False
        except OSError:
            return True


def _free_port(host: str = "127.0.0.1") -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


FIXTURE_WEB_CONTRACT: dict = {
    "start_command": ["python", "main.py", "--port", "0"],
    "workdir": ".",
    "env": {},
    "host": "127.0.0.1",
    "port": 0,
    "url": "",
    "ready_pattern": r"READY\s+(?P<url>https?://\S+)",
    "ready_timeout": 15.0,
    "health_path": "/health",
    "health_expect": {"status": 200, "json": {"ok": True}},
    "stop_command": [],
    "max_log_lines": 2000,
}


def normalize_web_contract(profile_or_contract: dict) -> dict:
    web = profile_or_contract.get("web") if isinstance(profile_or_contract, dict) else None
    raw = web if isinstance(web, dict) else profile_or_contract
    if not isinstance(raw, dict):
        raise ValueError("Web 画像必须声明 web 运行契约")
    contract = dict(FIXTURE_WEB_CONTRACT)
    if raw.get("delivery") == "web_service":
        contract["health_expect"] = {"status": 200}
        if raw.get("url") and raw.get("health_path"):
            contract["ready_pattern"] = ""
    contract.update({k: v for k, v in raw.items() if v is not None})
    if not contract.get("start_command"):
        raise ValueError("Web 运行契约缺少 start_command")
    if not isinstance(contract.get("health_expect", {}), dict):
        raise ValueError("Web 运行契约 health_expect 必须是对象")
    pattern = contract.get("ready_pattern") or ""
    if pattern:
        try:
            re.compile(pattern)
        except re.error as error:
            raise ValueError(f"Web 运行契约 ready_pattern 不是合法正则：{error}") from error
    if not pattern and not contract.get("url") and not contract.get("port"):
        raise ValueError("Web 运行契约必须提供 ready_pattern、url 或 port 之一来确定服务地址")
    try:
        contract["ready_timeout"] = float(contract.get("ready_timeout") or 15)
        contract["max_log_lines"] = max(50, int(contract.get("max_log_lines") or 2000))
    except (TypeError, ValueError) as error:
        raise ValueError(f"Web 运行契约超时/日志上限不合法：{error}") from error
    return contract


def _format_command(command, contract: dict, mapping: dict) -> list[str]:
    if isinstance(command, str):
        raw_argv = shlex.split(command)
    elif isinstance(command, (list, tuple)):
        raw_argv = [str(item) for item in command]
    else:
        raise ValueError("start_command 必须是字符串或数组")
    if not raw_argv:
        raise ValueError("start_command 不能为空")
    argv: list[str] = []
    python_bin = str(mapping.get("python") or sys.executable)
    for token in raw_argv:
        if token in {"python", "python3", "{python}"}:
            token = python_bin
        else:
            for key, value in mapping.items():
                token = token.replace("{" + key + "}", str(value))
        argv.append(token)
    return argv


def _port_from_argv(argv: list[str]) -> int:
    for index, token in enumerate(argv):
        text = str(token)
        if text == "--port" and index + 1 < len(argv):
            try:
                return int(argv[index + 1])
            except (TypeError, ValueError):
                return 0
        if text.startswith("--port="):
            try:
                return int(text.split("=", 1)[1])
            except (TypeError, ValueError):
                return 0
    return 0


def _resolve_browser_driver(contract: dict | None = None) -> tuple[list[str] | None, str]:
    raw = os.environ.get("IDEAFLOW_BROWSER_DRIVER")
    if raw is None and isinstance(contract, dict):
        configured = str(contract.get("browser_driver") or "").strip()
        if configured:
            raw = configured
    if raw is not None:
        raw = raw.strip()
        if not raw:
            return None, "浏览器驱动不可用：IDEAFLOW_BROWSER_DRIVER 未配置"
        path = Path(raw)
        if path.is_file():
            return ([sys.executable, str(path)] if path.suffix.lower() == ".py"
                    else [str(path)]), ""
        if raw.endswith(".py") or os.sep in raw or "/" in raw:
            return None, f"浏览器驱动不可用：未找到驱动文件 {raw}"
        return shlex.split(raw, posix=(os.name != "nt")), ""
    if DEFAULT_BROWSER_DRIVER.is_file():
        return [sys.executable, str(DEFAULT_BROWSER_DRIVER)], ""
    return None, "浏览器驱动不可用：未找到 scripts/browser_driver.py"


_BROWSER_ASSERTIONS = {
    "expect_text", "expect_no_text", "expect_selector", "expect_value",
    "expect_url_contains", "expect_count",
}
_BROWSER_ACTIONS = {"goto", "fill", "click", "wait_for", "screenshot", "press",
                    "select_option"} | _BROWSER_ASSERTIONS


def normalize_browser_steps(check: dict) -> list[dict]:
    steps: list[dict] = []
    for item in check.get("steps") or []:
        if isinstance(item, dict):
            steps.append(dict(item))
    if check.get("path"):
        steps.insert(0, {"action": "goto", "path": check["path"]})
    fill = check.get("fill")
    if isinstance(fill, dict):
        for selector, value in fill.items():
            steps.append({"action": "fill", "selector": selector, "value": value})
    elif isinstance(fill, list):
        for item in fill:
            if isinstance(item, dict):
                steps.append({"action": "fill", **item})
    click = check.get("click")
    if isinstance(click, str):
        steps.append({"action": "click", "selector": click})
    elif isinstance(click, dict):
        steps.append({"action": "click", **click})
    elif isinstance(click, list):
        for item in click:
            steps.append({"action": "click", "selector": item} if isinstance(item, str)
                         else {"action": "click", **item})
    wait_text = check.get("wait_text")
    if wait_text is not None:
        for item in ([wait_text] if isinstance(wait_text, (str, dict)) else list(wait_text)):
            steps.append({"action": "expect_text", **item} if isinstance(item, dict)
                         else {"action": "expect_text", "text": item})
    expect_text = check.get("expect_text")
    if expect_text is not None:
        for item in ([expect_text] if isinstance(expect_text, (str, dict)) else list(expect_text)):
            steps.append({"action": "expect_text", **item} if isinstance(item, dict)
                         else {"action": "expect_text", "text": item})
    expect_selector = check.get("expect_selector")
    if expect_selector is not None:
        for item in ([expect_selector] if isinstance(expect_selector, (str, dict))
                     else list(expect_selector)):
            steps.append({"action": "expect_selector", **item} if isinstance(item, dict)
                         else {"action": "expect_selector", "selector": item})
    for item in check.get("expect_value") or []:
        if isinstance(item, dict):
            steps.append({"action": "expect_value", **item})
    if check.get("screenshot"):
        flagged = check["screenshot"]
        name = flagged if isinstance(flagged, str) else str(check.get("id") or "page")
        steps.append({"action": "screenshot", "name": name})
    return steps


def _browser_steps_problem(steps: list[dict]) -> str:
    if not steps:
        return "浏览器检查缺少可执行步骤与可观察断言"
    assertions = [step for step in steps if step.get("action") in _BROWSER_ASSERTIONS]
    if not assertions:
        return "浏览器检查缺少可观察断言"
    for step in steps:
        action = str(step.get("action") or "")
        if action not in _BROWSER_ACTIONS:
            return f"浏览器检查包含未知动作：{action or '<空>'}"
        if action in {"fill"} and (not step.get("selector") or "value" not in step):
            return "fill 步骤缺少 selector 或 value"
        if action in {"click", "wait_for", "expect_selector"} and not step.get("selector"):
            return f"{action} 步骤缺少 selector"
        if action in {"expect_text", "expect_no_text"} and "text" not in step:
            return f"{action} 步骤缺少 text"
        if action == "expect_value" and not step.get("selector"):
            return "expect_value 步骤缺少 selector"
        selector = str(step.get("selector") or "").strip()
        if selector and re.search(r"[\u4e00-\u9fff]", selector) and not selector.startswith(
                ("text=", "text='", 'text="')):
            return (f"{action} 的 selector 必须是 CSS 选择器（如 #id/.class/tag），"
                    "不能直接写按钮或字段的中文文案")
    return ""


def _aggregate_status(results: list[dict]) -> str:
    statuses = {row.get("status") for row in results}
    if "failed" in statuses:
        return "failed"
    if "blocked" in statuses:
        return "blocked"
    if not statuses or "not_run" in statuses:
        return "not_run"
    return "passed"


# ---------------------------------------------------------------------------
# Web adapter
# ---------------------------------------------------------------------------


class WebAdapter(ProjectAdapter):
    def __init__(self) -> None:
        super().__init__(name="web", supported=True)

    # -- contract / profile ------------------------------------------------
    def validate_profile(self, profile: dict, spec: dict, scaffold: dict) -> None:
        self.validate_contract(spec, profile, scaffold)

    def validate_contract(self, spec: dict, profile: dict, scaffold: dict | None = None) -> None:
        if str(profile.get("app_type") or "") != "web":
            raise ValueError("Web 画像必须声明 app_type=web")
        web = profile.get("web")
        if not isinstance(web, dict):
            raise ValueError("Web 画像必须声明 web 运行契约")
        for key in ("start_command", "health_path"):
            if not web.get(key):
                raise ValueError(f"Web 画像缺少 {key}")
        if not isinstance(web.get("checks"), list) or not web["checks"]:
            raise ValueError("Web 画像缺少验收 checks")
        normalize_web_contract(web)
        for check in web["checks"]:
            if not isinstance(check, dict):
                raise ValueError("Web checks 每项必须是对象")
            kind = str(check.get("type") or "")
            if kind not in WEB_CHECK_TYPES:
                raise ValueError(f"Web checks 包含不支持的检查类型：{kind or '<空>'}")
            if kind == "http" and not self._has_http_assertion(check):
                raise ValueError(f"Web HTTP 检查缺少可观察断言：{check.get('id') or kind}")
            if kind == "page" and not self._has_page_assertion(check):
                raise ValueError(f"Web 页面检查缺少可观察断言：{check.get('id') or kind}")
            if kind == "browser":
                problem = _browser_steps_problem(normalize_browser_steps(check))
                if problem:
                    raise ValueError(f"Web 浏览器检查不合法（{check.get('id') or kind}）：{problem}")
        if scaffold is not None:
            from web_project import validate_web_profile
            validate_web_profile(spec, profile, scaffold)

    def prepare_workspace(self, source: str | Path, attempt_dir: str | Path, *,
                          attempt_root: str | Path | None = None) -> Path:
        return _copy_workspace(source, attempt_dir, attempt_root)

    def assemble(self, workspace: str | Path, spec: dict, scaffold: dict, profile: dict, *,
                 case_mapping: dict | None = None,
                 created_at: str | None = None) -> dict:
        from web_project import assemble_web
        return assemble_web(workspace, spec, scaffold, profile,
                            case_mapping=case_mapping, created_at=created_at)

    def run_checks(self, workspace: str | Path, manifest: dict, scaffold: dict,
                   profile: dict, *, python: str | None = None) -> dict:
        from web_project import run_checks
        return run_checks(workspace, manifest, scaffold, profile, python=python)

    # -- process lifecycle -------------------------------------------------
    def start(self, workspace: str | Path, *, command: list[str] | None = None,
              timeout: float | None = None, env: dict | None = None,
              contract: dict | None = None,
              python_executable: str | None = None) -> WebSession:
        root = Path(workspace).resolve()
        if not root.is_dir():
            raise RuntimeError(f"Web 启动失败：工作区不存在 {root}")
        raw_contract = contract or FIXTURE_WEB_CONTRACT
        contract = normalize_web_contract(raw_contract)
        ready_timeout = float(timeout if timeout is not None else contract.get("ready_timeout") or 15)
        host = str(contract.get("host") or "127.0.0.1")
        port_setting = contract.get("port") or 0
        raw_argv = command if command is not None else contract.get("start_command")
        if isinstance(raw_argv, str):
            probe_argv = shlex.split(raw_argv)
        else:
            probe_argv = [str(item) for item in (raw_argv or [])]
        explicit_port = _port_from_argv(probe_argv)
        fixed_port = explicit_port or (int(port_setting) if isinstance(port_setting, int)
                                       and port_setting > 0 else 0)
        placeholder_port = any("{port}" in str(item) for item in probe_argv)
        url_template_port = "{port}" in str(contract.get("url") or "")
        allocated_port = 0
        if placeholder_port or url_template_port:
            allocated_port = int(port_setting) if isinstance(port_setting, int) and port_setting > 0 \
                else _free_port(host)
            fixed_port = fixed_port or allocated_port
        if fixed_port and _port_in_use(host, fixed_port):
            raise RuntimeError(
                f"Web 启动失败：端口 {host}:{fixed_port} 已被占用，拒绝复用已有服务")
        base_url = ""
        if contract.get("url"):
            base_url = str(contract["url"])
            base_url = (base_url.replace("{host}", host)
                        .replace("{port}", str(fixed_port or allocated_port)))
        mapping = {
            "python": str(python_executable or sys.executable),
            "host": host,
            "port": fixed_port or allocated_port,
            "url": base_url,
            "workspace": str(root),
        }
        argv = _format_command(raw_argv, contract, mapping)
        for index, token in enumerate(argv):
            if token == str(base_url):
                continue
            argv[index] = token
        workdir = (root / str(contract.get("workdir") or ".")).resolve()
        try:
            workdir.relative_to(root)
        except ValueError as error:
            raise RuntimeError(f"Web 启动失败：workdir 越出工作区 {workdir}") from error
        if not workdir.is_dir():
            raise RuntimeError(f"Web 启动失败：workdir 不存在 {workdir}")
        runtime_parent = root.parent if root.parent.exists() else Path(tempfile.gettempdir())
        runtime_dir = Path(tempfile.mkdtemp(prefix=f"{root.name}-runtime-",
                                            dir=str(runtime_parent)))
        log_path = runtime_dir / "server.log"
        run_env = dict(os.environ)
        run_env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        if fixed_port or allocated_port:
            run_env.setdefault("HOST", host)
            run_env["PORT"] = str(fixed_port or allocated_port)
        if contract.get("env") and isinstance(contract["env"], dict):
            run_env.update({str(k): str(v) for k, v in contract["env"].items()})
        if env:
            run_env.update({str(k): str(v) for k, v in env.items()})
        tree = None
        try:
            pipes = dict(cwd=str(workdir), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=run_env)
            if os.name == "nt":
                # A venv launcher can exit before its interpreter releases the workspace.
                import io
                modules = str(ROOT / "modules")
                if modules not in sys.path:
                    sys.path.insert(0, modules)
                from requirements.ideaflow.cli_process import start_windows_tree
                process, tree = start_windows_tree(argv, **pipes)
                for channel in ("stdout", "stderr"):
                    setattr(process, channel, io.TextIOWrapper(getattr(process, channel),
                                                              encoding="utf-8", errors="replace"))
            else:
                process = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                    **pipes, **hidden_process_kwargs(new_group=True))
        except OSError as error:
            raise RuntimeError(f"Web 启动失败：无法启动进程 {argv[0]}：{error}") from error
        max_lines = int(contract.get("max_log_lines") or 2000)
        logs: deque = deque(maxlen=max_lines)
        log_lock = threading.Lock()
        messages: "queue.Queue[tuple[str, str]]" = queue.Queue()
        session = WebSession(
            process=process, process_tree=tree, url="", port=fixed_port or allocated_port, workspace=root,
            attempt_dir=root, logs=logs, contract=contract, runtime_dir=runtime_dir,
            log_path=log_path, expected_port=fixed_port or allocated_port,
            health_path=str(contract.get("health_path") or ""))

        def pump(stream, channel: str) -> None:
            try:
                for line in iter(stream.readline, ""):
                    clean = line.rstrip("\r\n")
                    with log_lock:
                        logs.append(redact_sensitive_text(f"[{channel}] {clean}"))
                    messages.put((channel, clean))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        for stream, channel in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            threading.Thread(target=pump, args=(stream, channel), daemon=True).start()
        self._write_log(session)
        pattern = contract.get("ready_pattern") or ""
        ready_url = base_url if not pattern and session.health_path else ""
        compiled = re.compile(pattern) if pattern else None
        deadline = time.monotonic() + ready_timeout
        try:
            while time.monotonic() < deadline:
                while True:
                    try:
                        _, line = messages.get_nowait()
                    except queue.Empty:
                        break
                    if compiled:
                        match = compiled.search(line)
                        if match:
                            groups = match.groupdict()
                            ready_url = groups.get("url") or (match.group(1) if match.groups() else "")
                            ready_url = str(ready_url or "").strip()
                            if ready_url:
                                break
                if ready_url:
                    break
                if process.poll() is not None:
                    time.sleep(0.1)
                    while True:
                        try:
                            _, line = messages.get_nowait()
                        except queue.Empty:
                            break
                    session.exit_code = process.returncode
                    self._write_log(session)
                    detail = " | ".join(str(item) for item in list(logs)[-5:])[:400]
                    raise RuntimeError(
                        f"Web 启动失败（exit={process.returncode}）：{detail}")
                time.sleep(0.05)
            if not ready_url and base_url:
                ready_url = base_url
            if not ready_url:
                raise RuntimeError("Web 启动超时：未获得服务地址")
            parsed = urlparse(ready_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise RuntimeError(f"Web 启动失败：无法解析服务地址 {ready_url!r}")
            ready_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if fixed_port and ready_port != fixed_port:
                raise RuntimeError(
                    f"Web 启动失败：服务声明端口 {ready_port} 与配置端口 {fixed_port} 不一致")
            session.url = ready_url.rstrip("/")
            session.port = ready_port
            if session.health_path:
                remaining = max(2.0, deadline - time.monotonic())
                if not self.wait_ready(session, timeout=remaining):
                    raise RuntimeError("Web 服务未进入就绪状态：健康检查未通过")
        except Exception:
            self.stop(session)
            raise
        return session

    def wait_ready(self, session: WebSession, timeout: float = 10.0) -> bool:
        if session is None:
            return False
        if session.process is not None and session.process.poll() is not None:
            session.exit_code = session.process.returncode
            return False
        if not session.health_path:
            return True
        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            if session.process.poll() is not None:
                session.exit_code = session.process.returncode
                return False
            ok, _, _, _ = self._probe_health(session)
            if ok:
                return True
            time.sleep(0.1)
        return False

    def health_check(self, session: WebSession) -> dict:
        base = {"target": "web/entry", "type": "health"}
        if session is None:
            return {**base, "status": "not_run", "detail": "没有运行会话"}
        if not session.health_path:
            return {**base, "status": "not_run", "detail": "运行契约未配置 health_path"}
        ok, status_code, payload, error = self._probe_health(session)
        result = {**base, "status": "passed" if ok else "failed",
                  "url": session.url + session.health_path}
        if status_code is not None:
            result["status_code"] = status_code
        if payload is not None:
            result["payload"] = payload
        if error:
            result["detail"] = error
        return result

    def _probe_health(self, session: WebSession) -> tuple[bool, int | None, object, str]:
        if session.process is not None and session.process.poll() is not None:
            return False, None, None, f"服务进程已退出（exit={session.process.returncode}）"
        url = session.url + session.health_path
        expect = session.contract.get("health_expect") or {"status": 200}
        try:
            request = urllib.request.Request(url, method="GET")
            with _opener_for(url).open(request, timeout=2.0) as response:
                status_code = int(response.status)
                raw = response.read().decode("utf-8", "replace")
                headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
        except urllib.error.HTTPError as error:
            status_code = int(error.code)
            raw = error.read().decode("utf-8", "replace")
            headers = {}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            return False, None, None, f"{type(error).__name__}: {error}"
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = None
        problems: list[str] = []
        expected_status = expect.get("status", 200)
        allowed = expected_status if isinstance(expected_status, list) else [expected_status]
        if status_code not in [int(item) for item in allowed]:
            problems.append(f"健康检查 HTTP {status_code} 不在预期 {allowed}")
        json_expect = expect.get("json")
        if isinstance(json_expect, dict):
            if not isinstance(payload, dict):
                problems.append("健康检查响应不是 JSON 对象")
            else:
                for key, value in json_expect.items():
                    if payload.get(key) != value:
                        problems.append(f"健康检查 JSON {key}={payload.get(key)!r} != {value!r}")
        json_contains = expect.get("json_contains")
        if isinstance(json_contains, dict) and isinstance(payload, dict):
            for key, value in json_contains.items():
                if payload.get(key) != value:
                    problems.append(f"健康检查 JSON {key}={payload.get(key)!r} != {value!r}")
        for key, value in (expect.get("header_contains") or {}).items():
            if str(value).lower() not in headers.get(str(key).lower(), ""):
                problems.append(f"健康检查响应头 {key} 不含 {value!r}")
        for token in expect.get("body_contains") or []:
            if str(token) not in raw:
                problems.append(f"健康检查响应体缺少 {token!r}")
        return not problems, status_code, payload, "；".join(problems)

    # -- functional checks -------------------------------------------------
    def run_functional_checks(self, session: WebSession | None, checks: list[dict] | None) -> dict:
        if session is None:
            return {"status": "not_run", "checks": [], "blocked_reason": "",
                    "detail": "没有可检查的运行会话"}
        if not isinstance(checks, (list, tuple)) or not checks:
            return {"status": "not_run", "checks": [], "blocked_reason": "",
                    "detail": "检查列表为空，未执行任何功能验收"}
        results: list[dict] = []
        blocked_reason = ""
        fatal_exception = False
        try:
            for check in checks:
                if not isinstance(check, dict):
                    results.append({"id": "invalid", "type": "", "status": "failed",
                                    "target": "web/entry", "detail": "检查定义不是对象"})
                    continue
                check_id = str(check.get("id") or check.get("type") or "check")
                kind = str(check.get("type") or "")
                if kind not in WEB_CHECK_TYPES:
                    results.append({"id": check_id, "type": kind, "status": "failed",
                                    "target": check.get("target") or "web/entry",
                                    "detail": f"不支持的 Web 检查类型：{kind or '<空>'}"})
                    continue
                target = str(check.get("target") or (
                    "web/backend" if kind == "http" else "web/frontend"))
                if kind == "http":
                    if not self._has_http_assertion(check):
                        results.append({"id": check_id, "type": kind, "status": "failed",
                                        "target": target,
                                        "detail": "HTTP 检查缺少可观察断言"})
                        continue
                    results.append(self._run_http_check(session, check, check_id, target))
                elif kind == "page":
                    if not self._has_page_assertion(check):
                        results.append({"id": check_id, "type": kind, "status": "failed",
                                        "target": target, "detail": "页面检查缺少可观察断言"})
                        continue
                    results.append(self._run_page_check(session, check, check_id, target))
                else:
                    result = self._run_browser_check(session, check, check_id, target)
                    if result.get("status") == "blocked" and result.get("detail"):
                        blocked_reason = blocked_reason or str(result["detail"])
                    results.append(result)
        except Exception as error:
            fatal_exception = True
            results.append({"id": "runtime", "type": "", "status": "failed",
                            "target": "web/entry",
                            "detail": f"{type(error).__name__}: {error}"})
        finally:
            if fatal_exception:
                self.stop(session)
        status = _aggregate_status(results)
        return {"status": status, "checks": results,
                "blocked_reason": blocked_reason if status == "blocked" else "",
                "detail": "" if results else "未执行任何检查"}

    @staticmethod
    def _has_http_assertion(check: dict) -> bool:
        if any(key in check for key in (
                "expect_status", "expect_json_contains", "expect_json_equals",
                "expect_list_contains", "expect_header", "expect_body_contains")):
            return True
        return False

    @staticmethod
    def _has_page_assertion(check: dict) -> bool:
        if check.get("must_contain") or check.get("must_not_contain"):
            return True
        return bool(check.get("expect_text"))

    def _run_http_check(self, session: WebSession, check: dict, check_id: str,
                        target: str) -> dict:
        method = str(check.get("method") or "GET").upper()
        path = str(check.get("path") or "/")
        url = session.url + path
        body = check.get("json")
        data = None
        headers = {str(k): str(v) for k, v in (check.get("headers") or {}).items()}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json; charset=utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        timeout = float(check.get("timeout") or 5.0)
        try:
            with _opener_for(url).open(request, timeout=timeout) as response:
                status_code = int(response.status)
                raw = response.read().decode("utf-8", "replace")
                response_headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
        except urllib.error.HTTPError as error:
            status_code = int(error.code)
            raw = error.read().decode("utf-8", "replace")
            response_headers = {str(k).lower(): str(v) for k, v in error.headers.items()}
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = None
        problems: list[str] = []
        if "expect_status" in check:
            expected = check["expect_status"]
            allowed = expected if isinstance(expected, list) else [expected]
            if status_code not in [int(item) for item in allowed]:
                problems.append(f"HTTP {status_code} != {expected}")
        for key, value in (check.get("expect_json_contains") or {}).items():
            actual = payload.get(key) if isinstance(payload, dict) else None
            if actual != value:
                problems.append(f"JSON {key}={actual!r} != {value!r}")
        if isinstance(check.get("expect_json_equals"), dict):
            if payload != check["expect_json_equals"]:
                problems.append(f"JSON 响应与预期不一致：{payload!r}")
        for key, expected_item in (check.get("expect_list_contains") or {}).items():
            rows = payload.get(key) if isinstance(payload, dict) else None
            if not isinstance(rows, list) or not any(
                    isinstance(row, dict) and all(row.get(k) == v for k, v in expected_item.items())
                    for row in rows):
                problems.append(f"JSON 列表 {key} 未包含 {expected_item!r}")
        for key, value in (check.get("expect_header") or {}).items():
            if str(value).lower() not in response_headers.get(str(key).lower(), ""):
                problems.append(f"响应头 {key} 不包含 {value!r}")
        for token in check.get("expect_body_contains") or []:
            if str(token) not in raw:
                problems.append(f"响应体缺少 {token!r}")
        return {"id": check_id, "type": "http", "target": target,
                "status": "failed" if problems else "passed",
                "detail": "；".join(problems), "status_code": status_code,
                "payload": payload}

    def _run_page_check(self, session: WebSession, check: dict, check_id: str,
                        target: str) -> dict:
        path = str(check.get("path") or "/")
        url = session.url + path
        with _opener_for(url).open(urllib.request.Request(url, method="GET"),
                                   timeout=float(check.get("timeout") or 5.0)) as response:
            status_code = int(response.status)
            html = response.read().decode("utf-8", "replace")
        missing = [token for token in (check.get("must_contain") or []) if token not in html]
        forbidden = [token for token in (check.get("must_not_contain") or []) if token in html]
        expected_status = int(check.get("expect_status") or 200)
        problems = [f"HTTP {status_code} != {expected_status}"] if status_code != expected_status else []
        problems += [f"页面缺少 {token!r}" for token in missing]
        problems += [f"页面不应包含 {token!r}" for token in forbidden]
        return {"id": check_id, "type": "page", "target": target,
                "status": "failed" if problems else "passed",
                "detail": "；".join(problems), "status_code": status_code}

    def _run_browser_check(self, session: WebSession, check: dict, check_id: str,
                           target: str) -> dict:
        base = {"id": check_id, "type": "browser", "target": target}
        driver, reason = _resolve_browser_driver(session.contract)
        trusted = (driver == [sys.executable, str(DEFAULT_BROWSER_DRIVER)]
                   and not DEFAULT_BROWSER_DRIVER.resolve().is_relative_to(session.workspace.resolve()))
        kind = "real_browser" if trusted else "stub"
        base["driver_kind"] = kind
        if driver is None:
            return {**base, "status": "blocked", "code": "RUNNER_UNAVAILABLE",
                    "detail": redact_sensitive_text(reason)}
        steps = normalize_browser_steps(check)
        problem = _browser_steps_problem(steps)
        if problem:
            return {**base, "status": "failed", "detail": problem}
        runtime_dir = session.runtime_dir or (session.workspace.parent)
        screenshot_dir = Path(runtime_dir) / "screenshots"
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            **network_options(check),
            "url": session.url,
            "check_id": check_id,
            "steps": steps,
            "project_root": str(session.workspace),
            "screenshot_dir": str(screenshot_dir),
            "timeout_ms": int(check.get("timeout_ms") or 15000),
            "fail_on_console_error": bool(check.get("fail_on_console_error", True)),
        }
        timeout_s = float(check.get("timeout_ms") or 15000) / 1000.0 + 10.0
        if "_deadline" in check:
            timeout_s = min(timeout_s, max(.001, check["_deadline"] - time.monotonic()))
            payload["timeout_ms"] = min(payload["timeout_ms"], max(1, int(timeout_s * 1000)))
        try:
            completed = run_managed_tree(
                driver, input=json.dumps(payload, ensure_ascii=False), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout_s,
                cwd=str(ROOT if (ROOT / "scripts").is_dir() else Path.cwd()),
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                **hidden_process_kwargs())
        except subprocess.TimeoutExpired:
            return {**base, "status": "error", "code": "RUNNER_TIMEOUT",
                    "category": "runner", "target": "runner",
                    "detail": "浏览器驱动执行超时"}
        except OSError as error:
            return {**base, "status": "blocked", "code": "RUNNER_START_FAILED",
                    "category": "runner", "target": "runner",
                    "detail": redact_sensitive_text(f"浏览器驱动无法启动：{error}")}
        parsed = redact_data(_parse_driver_output(completed.stdout))
        if parsed is None:
            detail = redact_sensitive_text(completed.stderr or completed.stdout or "").strip()[:300]
            if completed.returncode == 3:
                return {**base, "status": "blocked", "code": "RUNNER_UNAVAILABLE",
                        "category": "runner", "target": "runner",
                        "detail": detail or "浏览器驱动不可用"}
            return {**base, "status": "error", "code": "RUNNER_BAD_OUTPUT",
                    "category": "runner", "target": "runner",
                    "detail": f"浏览器驱动输出无法解析（exit={completed.returncode}）：{detail}"}
        driver_status = str(parsed.get("status") or "failed")
        evidence = {
            "driver_kind": kind,
            "network": parsed.get("network") or {},
            "steps": parsed.get("steps") or [],
            "console_errors": parsed.get("console_errors") or [],
            "console_fatal_errors": parsed.get("console_fatal_errors") or [],
            "screenshots": parsed.get("screenshots") or [],
        }
        if driver_status == "blocked":
            return {**base, "status": "blocked", "code": "RUNNER_UNAVAILABLE",
                    "category": "runner", "target": "runner",
                    "detail": str(parsed.get("reason") or "浏览器驱动不可用"),
                    "evidence": evidence}
        if driver_status == "error":
            return {**base, "status": "error",
                    "code": str(parsed.get("code") or "RUNNER_ERROR"),
                    "category": "runner", "target": "runner",
                    "detail": str(parsed.get("reason") or "浏览器运行器错误"),
                    "evidence": evidence}
        if completed.returncode != 0 or driver_status != "passed":
            return {**base, "status": "failed",
                    "detail": str(parsed.get("reason") or "浏览器交互断言失败"),
                    "evidence": evidence}
        return {**base, "status": "passed", "detail": "", "evidence": evidence}

    def collect_evidence(self, session: WebSession | None, results: dict) -> dict:
        if session is None:
            return {"checks": results}
        self._write_log(session)
        return {
            "url": redact_url(session.url),
            "port": session.port,
            "workspace": str(session.workspace),
            "runtime_dir": str(session.runtime_dir) if session.runtime_dir else "",
            "log_path": str(session.log_path) if session.log_path else "",
            "startup_logs": list(session.logs)[-20:],
            "exit_code": session.exit_code if session.exit_code is not None else (
                session.process.poll() if session.process else None),
            "checks": results,
        }

    def resolve_repair_targets(self, failures: list[dict]) -> list[str]:
        targets: list[str] = []
        for failure in failures or []:
            if not isinstance(failure, dict):
                continue
            if failure.get("status") not in {"failed", "blocked", "error"}:
                continue
            if str(failure.get("category") or "") == "runner":
                continue  # 运行器/地址类错误不派给前端业务返修
            target = failure.get("repair_target") or failure.get("target")
            if not target:
                kind = failure.get("type")
                if kind in {"browser", "page"}:
                    target = "web/frontend"
                elif kind == "http":
                    target = "web/backend"
                elif kind in {"health", "startup", "process"}:
                    target = "web/entry"
                elif failure.get("selector") or failure.get("step"):
                    target = "web/frontend"
                elif failure.get("contract_ref") or failure.get("route"):
                    target = "web/backend"
                else:
                    target = "web/entry"
            if target not in targets:
                targets.append(target)
        return targets

    def _write_log(self, session: WebSession) -> None:
        if session.log_path is None:
            return
        try:
            with open(session.log_path, "w", encoding="utf-8", newline="\n") as handle:
                for line in list(session.logs):
                    handle.write(str(line) + "\n")
        except OSError:
            pass

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        if process is None or process.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, timeout=10,
                               **hidden_process_kwargs())
            else:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                if process.poll() is None:
                    raise
            # TerminateProcess is asynchronous on Windows. Reap before reporting stopped.
            process.wait(timeout=4)

    def stop(self, session: WebSession | None) -> None:
        if session is None or session.stopped:
            return
        try:
            stop_command = session.contract.get("stop_command") if session.contract else None
            if stop_command and session.process is not None and session.process.poll() is None:
                try:
                    subprocess.run([str(part) for part in stop_command],
                                   cwd=str(session.workspace), capture_output=True,
                                   timeout=10, **hidden_process_kwargs())
                except (OSError, subprocess.SubprocessError):
                    pass
            if session.process_tree is not None:
                try:
                    session.process_tree.stop()
                finally:
                    session.process_tree.close()
                    session.process_tree = None
            self._terminate(session.process)
            if session.process is not None:
                session.exit_code = session.process.poll()
            self._write_log(session)
        finally:
            session.stopped = True


def _parse_driver_output(stdout: str) -> dict | None:
    text = (stdout or "").strip()
    if not text:
        return None
    for candidate in [text] + list(reversed(text.splitlines())):
        candidate = candidate.strip()
        if not candidate or not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


class CliBoundaryAdapter(CliAdapter):
    """Marker kept for backwards imports; CLI behavior lives in CliAdapter."""


class StaticWebAdapter(WebAdapter):
    """Single/multi-file static Web: no backend, verified via file:// browser checks."""

    def __init__(self) -> None:
        ProjectAdapter.__init__(self, name="static_web", supported=True)

    def validate_profile(self, profile: dict, spec: dict, scaffold: dict) -> None:
        self.validate_contract(spec, profile, scaffold)

    def validate_contract(self, spec: dict, profile: dict, scaffold: dict | None = None) -> None:
        declared = str(profile.get("app_type") or "").strip().lower()
        if declared not in {"", "web", "static", "static_web"}:
            raise ValueError("静态 Web 画像必须声明 app_type=web 或 static_web")
        web = profile.get("web")
        if not isinstance(web, dict):
            raise ValueError("静态 Web 画像必须声明 web 契约")
        checks = web.get("checks")
        if not isinstance(checks, list) or not checks:
            raise ValueError("静态 Web 画像缺少验收 checks")
        has_browser = False
        for check in checks:
            if not isinstance(check, dict):
                raise ValueError("Web checks 每项必须是对象")
            kind = str(check.get("type") or "")
            if kind not in {"page", "browser"}:
                raise ValueError(f"静态 Web 不支持 {kind or '<空>'} 检查；应使用 page/browser 基于 file:// 验收")
            if kind == "page" and not self._has_page_assertion(check):
                raise ValueError(f"Web 页面检查缺少可观察断言：{check.get('id') or kind}")
            if kind == "browser":
                problem = _browser_steps_problem(normalize_browser_steps(check))
                if problem:
                    raise ValueError(f"Web 浏览器检查不合法（{check.get('id') or kind}）：{problem}")
                has_browser = True
        if not has_browser:
            raise ValueError("静态 Web 至少需要一条 browser 类型检查，以 file:// 验证离线交互")
        if scaffold is not None:
            from web_project import validate_static_profile
            validate_static_profile(spec, profile, scaffold)

    def assemble(self, workspace: str | Path, spec: dict, scaffold: dict, profile: dict, *,
                 case_mapping: dict | None = None,
                 created_at: str | None = None) -> dict:
        from web_project import assemble_static
        return assemble_static(workspace, spec, scaffold, profile,
                               case_mapping=case_mapping, created_at=created_at)

    def run_checks(self, workspace: str | Path, manifest: dict, scaffold: dict,
                   profile: dict, *, python: str | None = None) -> dict:
        from web_project import run_static_checks
        return run_static_checks(workspace, manifest, scaffold, profile, python=python)

    def start(self, workspace: str | Path, *, command=None, timeout=None, env=None,
              contract: dict | None = None, python_executable: str | None = None) -> WebSession:
        root = Path(workspace).resolve()
        raw = contract or {}
        entry = str(raw.get("entry") or "index.html")
        entry_path = (root / entry).resolve()
        try:
            entry_path.relative_to(root)
        except ValueError as error:
            raise RuntimeError(f"静态 Web 入口越出工作区：{entry}") from error
        if not entry_path.is_file():
            raise RuntimeError(f"静态 Web 入口不存在：{entry}")
        runtime_dir = Path(tempfile.mkdtemp(prefix=f"{root.name}-static-",
                                            dir=str(root.parent if root.parent.exists()
                                                    else Path(tempfile.gettempdir()))))
        contract_for_session = dict(raw)
        contract_for_session["entry"] = entry
        return WebSession(
            process=None, url=entry_path.as_uri(), port=0, workspace=root,
            attempt_dir=root, contract=contract_for_session, runtime_dir=runtime_dir,
            log_path=runtime_dir / "static.log", health_path="")

    @staticmethod
    def _entry_path(session) -> Path:
        entry = str((session.contract or {}).get("entry") or "index.html")
        return (session.workspace / entry).resolve()

    def wait_ready(self, session, timeout: float = 10.0) -> bool:
        return bool(session is not None and self._entry_path(session).is_file())

    def health_check(self, session) -> dict:
        if session is None:
            return {"target": "web/entry", "type": "health", "status": "not_run",
                    "detail": "没有静态页面会话"}
        ok = self._entry_path(session).is_file()
        return {"target": "web/entry", "type": "health",
                "status": "passed" if ok else "failed",
                "detail": "" if ok else "入口文件不存在", "url": session.url}

    def _run_page_check(self, session: WebSession, check: dict, check_id: str,
                        target: str) -> dict:
        entry = self._entry_path(session)
        raw_path = str(check.get("path") or "")
        if raw_path in {"", "/", entry.name, "/" + entry.name}:
            path = entry
        else:
            path = (session.workspace / raw_path.lstrip("/")).resolve()
            try:
                path.relative_to(session.workspace.resolve())
            except ValueError:
                return {"id": check_id, "type": "page", "target": target,
                        "status": "failed", "detail": "页面路径越出工作区"}
        if not path.is_file():
            return {"id": check_id, "type": "page", "target": target,
                    "status": "failed", "detail": f"页面不存在：{raw_path}"}
        text = path.read_text(encoding="utf-8", errors="replace")
        problems = []
        for token in check.get("must_contain") or []:
            if str(token) not in text:
                problems.append(f"页面缺少 {token!r}")
        for token in check.get("must_not_contain") or []:
            if str(token) in text:
                problems.append(f"页面不应包含 {token!r}")
        return {"id": check_id, "type": "page", "target": target,
                "status": "failed" if problems else "passed",
                "detail": "；".join(problems)}

    def _run_browser_check(self, session: WebSession, check: dict, check_id: str,
                           target: str) -> dict:
        steps = normalize_browser_steps(check)
        if not any(step.get("action") == "goto" for step in steps):
            steps.insert(0, {"action": "goto", "path": ""})
        else:
            for step in steps:
                if step.get("action") == "goto" and str(step.get("path") or "") in {
                        "/", "index.html", "/index.html"}:
                    step["path"] = ""
        return super()._run_browser_check(
            session, {**check, "steps": steps, "path": "", "fill": None, "click": None,
                      "wait_text": None, "expect_text": None, "expect_selector": None,
                      "expect_value": [], "screenshot": False}, check_id, target)

    def stop(self, session) -> None:
        if session is not None:
            session.stopped = True


ADAPTERS = {"cli": CliAdapter(), "web": WebAdapter(), "web_service": WebAdapter(),
            "static_web": StaticWebAdapter()}


def resolve_capability(spec: dict, profile: dict | None = None, *,
                       require_explicit: bool = False) -> str:
    """Return cli / web_service / static_web from app_type + delivery contract."""
    app_type = resolve_project_type(spec, profile, require_explicit=require_explicit)
    if app_type not in {"cli", "web", "static_web", "static"}:
        return app_type
    try:
        import stage_context
        contract = stage_context.delivery_contract(spec, profile)
        if contract.get("supported") is False:
            return str(contract.get("app_type") or app_type)
        return str(contract.get("capability") or (
            "static_web" if app_type in {"web", "static_web", "static"}
            and not contract.get("allows_backend", False) else app_type))
    except ValueError:
        raise
    except Exception:
        return "web_service" if app_type == "web" else "cli"


def resolve_project_type(spec: dict, profile: dict | None = None, *,
                         require_explicit: bool = False) -> str:
    explicit = str(spec.get("app_type") or "").strip().lower()
    profile_type = str((profile or {}).get("app_type") or "").strip().lower() if isinstance(profile, dict) else ""
    family = lambda value: "web" if value in {"web", "static_web", "static"} else value  # noqa: E731
    if explicit and profile_type and family(explicit) != family(profile_type):
        raise ValueError(f"规格项目类型 {explicit} 与产品画像 {profile_type} 不一致")
    if explicit:
        return explicit
    legacy = _legacy_standard_type(spec)
    if legacy:
        return legacy
    # 画像/关键词不能替规格重新决定项目类型；缺字段返回规格阶段补全。
    raise ValueError("规格未冻结项目类型 app_type，请返回规格阶段补全后再编码")


def adapter_for(spec: dict, profile: dict | None = None, *,
                require_explicit: bool = False) -> ProjectAdapter:
    capability = resolve_capability(spec, profile, require_explicit=require_explicit)
    adapter = ADAPTERS.get(capability)
    if adapter is None:
        raise UnsupportedProjectType(capability, f"未登记的项目类型 {capability}，拒绝按 CLI 处理")
    adapter.ensure_supported(spec)
    return adapter
