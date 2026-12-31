"""Opt-in, workspace-based execution of frozen IdeaFlow tasks."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import ast
from datetime import datetime, timezone
import difflib
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import threading
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from codegen import match_module as _match_module
import assembly
import scaffold_check
import testgen
import execution_loop
import design_guide
import execution_contract
import file_scope
from process_capture import run_command
import scaffold_contract
from win_process import hidden_process_kwargs


class AgenticExecutionError(RuntimeError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(f"{code}: {detail}")


class _FairRLock:
    """FIFO 公平可重入锁：按到达顺序授予工作区访问权，避免并发任务被后继任务插队饥饿。"""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._owner: int | None = None
        self._depth = 0
        self._waiters: deque[object] = deque()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        me = threading.get_ident()
        with self._cond:
            if self._owner == me:
                self._depth += 1
                return True
            if self._owner is None and not self._waiters:
                self._owner = me
                self._depth = 1
                return True
            if not blocking:
                return False
            token = object()
            self._waiters.append(token)
            deadline = None if timeout is None or timeout < 0 else (time.monotonic() + timeout)
            try:
                while not (self._owner is None and self._waiters and self._waiters[0] is token):
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            self._waiters.remove(token)
                            if self._owner is None and self._waiters:
                                self._cond.notify_all()
                            return False
                        self._cond.wait(remaining)
                    else:
                        self._cond.wait()
                self._waiters.popleft()
                self._owner = me
                self._depth = 1
                return True
            except BaseException:
                if token in self._waiters:
                    self._waiters.remove(token)
                    if self._owner is None and self._waiters:
                        self._cond.notify_all()
                raise

    def release(self) -> None:
        me = threading.get_ident()
        with self._cond:
            if self._owner != me:
                raise RuntimeError("cannot release un-acquired lock")
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._cond.notify_all()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


_LOCKS = WeakValueDictionary()
_LOCK_GUARD = threading.Lock()


def _workspace_lock(out_dir):
    key = Path(out_dir).resolve()
    with _LOCK_GUARD:
        return _LOCKS.setdefault(key, _FairRLock())


def is_agentic_mode() -> bool:
    """Route B 是默认执行模式；仅在显式关闭时才回退 Legacy。"""
    value = os.getenv("IDEAFLOW_EXECUTION_MODE", "").strip().lower()
    return value not in {"legacy", "off", "0", "false", "no"}


def _resolve_executable(name: str) -> str:
    """把 Windows 的 .cmd/.bat 启动器解析为可安全 spawn 的命令前缀。"""
    exe = shutil.which(name)
    if exe:
        suffix = Path(exe).suffix.lower()
        if suffix in {".cmd", ".bat"}:
            shell = shutil.which("cmd") or shutil.which("cmd.exe")
            if not shell:
                raise AgenticExecutionError("CLI_START_FAILED", "Windows 上找不到 cmd.exe")
            return [shell, "/d", "/s", "/c", exe]
        if suffix == ".ps1":
            shell = shutil.which("powershell") or shutil.which("pwsh")
            if not shell:
                raise AgenticExecutionError("CLI_START_FAILED", "Windows 上找不到 PowerShell")
            return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe]
    return [exe] if exe else []


def _profile_map(data: dict) -> dict:
    raw = data.get("profiles", data) if isinstance(data, dict) else {}
    if isinstance(raw, list):
        return {str(item.get("id")): item for item in raw if isinstance(item, dict) and item.get("id")}
    return raw if isinstance(raw, dict) else {}


def _workbuddy_agentic_command(command: list[str], model: str) -> list[str]:
    """从 WorkBuddy 文本配置推导可编辑工作区的 agentic 调用参数。"""
    if any(arg in {"--permission-mode", "--dangerously-skip-permissions", "-y"} for arg in command):
        return list(command)
    argv = list(command)
    if "-p" not in argv and "--print" not in argv:
        argv.append("-p")
    argv += ["--permission-mode", "bypassPermissions", "-y", "--tools", "default",
             "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    if model:
        argv += ["--model", model]
    return argv


def resolve_agentic_cli(repo_root: Path | None = None) -> dict:
    root = repo_root or Path(__file__).resolve().parents[3]
    override = os.getenv("IDEAFLOW_AGENTIC_CLI_CMD", "").strip()
    profile = {}
    agentic_kind = ""
    try:
        if override:
            command = json.loads(override) if override.startswith("[") else [override]
        else:
            configured = os.getenv("IDEAFLOW_CLI_CONFIG", "").strip()
            candidates = ([Path(configured)] if configured else
                          [root / "cli-config.local.json",
                           root / "output" / "cli-config.local.json"])
            config = next((path for path in candidates if path.is_file()), candidates[-1])
            data = json.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
            agentic = data.get("agentic_cli") if isinstance(data, dict) else None
            profiles = _profile_map(data)
            selected = (os.getenv("IDEAFLOW_AGENTIC_PROFILE", "").strip()
                        or (data.get("agentic_profile") if isinstance(data, dict) else "") or "")
            if isinstance(agentic, dict) and agentic.get("command"):
                profile = {**agentic, **agentic.get("cli_config", {})}
                command = profile.get("command")
            elif selected and selected in profiles:
                profile = profiles[selected]
                profile = {**profile, **profile.get("cli_config", {})}
                command = profile.get("agentic_command") or profile.get("command")
            else:
                profile = profiles.get("cli-codex-astra", {})
                profile = {**profile, **profile.get("cli_config", {})}
                command = profile.get("command") or ["codex"]
            if isinstance(command, str):
                command = [command]
            if not profile.get("agentic_command") and command:
                first = Path(str(command[0])).stem.lower()
                protocol = str(profile.get("protocol") or "").lower()
                if first in {"codebuddy", "codebuddy-code"} or protocol == "workbuddy-jsonl":
                    agentic_kind = "workbuddy"
                elif first == "codex":
                    agentic_kind = "codex"
        if not isinstance(command, list) or not command or not all(
                isinstance(s, str) and s.strip() for s in command):
            raise ValueError("command 必须为非空参数数组")
        if agentic_kind == "workbuddy":
            command = _workbuddy_agentic_command(command, str(profile.get("model") or ""))
    except (ValueError, OSError, AttributeError, TypeError) as exc:
        raise AgenticExecutionError("CLI_CONFIG_INVALID", str(exc)) from exc
    prefix = _resolve_executable(command[0])
    exe = prefix[0] if prefix else ""
    if not exe and not override:
        exe = shutil.which("codex") or shutil.which("agy")
        prefix = [exe] if exe else []
        command = [exe] if exe else command
    if not exe:
        raise AgenticExecutionError("CLI_START_FAILED", "未找到 Agentic CLI，请配置 IDEAFLOW_AGENTIC_CLI_CMD")
    fallback_model = "codebuddy" if agentic_kind == "workbuddy" else "gpt-6.3-astra"
    model = os.getenv("IDEAFLOW_AGENTIC_MODEL", "").strip() or profile.get("model") or fallback_model
    if not isinstance(model, str):
        raise AgenticExecutionError("CLI_CONFIG_INVALID", "model 必须为字符串")
    return {"command": [*prefix, *command[1:]], "model": model}


def prepare_agentic(out_dir: Path, spec: dict, *, web_quality_policy="legacy") -> dict:
    if web_quality_policy not in ("legacy", "v2"):
        raise ValueError("invalid web_quality_policy")
    scaffold = scaffold_contract.build_scaffold_contract(
        spec, created_at=spec.get("created_at"), physical_assets=True)
    previous = file_scope.resolve_inside(out_dir, "scaffold_contract.json")
    if previous.is_file():
        stored = json.loads(previous.read_bytes())
        if stored.get("contract_hash") == scaffold["contract_hash"] and stored.get("created_at"):
            scaffold["created_at"] = stored["created_at"]
    contract = spec.get("delivery_contract") or {}
    entry = scaffold["assembly"]["entry_file"]
    capability = contract.get("capability") or (
        "web_service" if scaffold["app_type"] == "web" and contract.get("allows_backend")
        else "static_web" if scaffold["app_type"] == "web" else "cli")
    profile = {"app_type": scaffold["app_type"], "delivery_contract": contract,
               "capability": capability, "entry_file": entry}
    from workbench_tacc import _paired_profile
    profile = {**(_paired_profile(spec) or {}), **profile}
    if capability == "web_service":
        health = (contract.get("user_io") or {}).get("health_path") or "/api/health"
        profile["web"] = {"health_expect": {"status": 200}, **(profile.get("web") or {}),
                          "entry": entry, "url": "http://127.0.0.1:{port}/",
                          "health_path": health, "delivery": "web_service",
                          "start_command": ["python", entry, "--host", "127.0.0.1", "--port", "{port}"]}
        profile["health_check"] = {"mode": "http_get", "url": f"http://127.0.0.1:8000{health}",
                                   "expected_exit_codes": [0], "timeout_seconds": 15}
    manifest = scaffold_contract.build_manifest_draft(
        spec, scaffold, profile=profile, created_at=scaffold["created_at"])
    for name, data in (("scaffold_contract.json", scaffold), ("app_manifest.json", manifest)):
        scaffold_contract.write_json(file_scope.resolve_inside(out_dir, name), data)
    packages = {Path("tests")}
    for module in scaffold["modules"]:
        path = Path(module["file_path"])
        if path.suffix == ".py" and path.parts[0] == "src":
            packages.update(p for p in path.parents if p.parts)
    for package in packages:
        init = file_scope.resolve_inside(out_dir, package / "__init__.py")
        init.parent.mkdir(parents=True, exist_ok=True)
        if not init.exists():
            init.touch()
    return {"mode": "agentic", "scaffold": scaffold, "profile": profile,
            "web_quality_policy": web_quality_policy,
            "plan": {}, "cases": {"cases": []}, "done": []}


_FROZEN = ("spec.json", "spec.v*.json", "plan.json", "plan-*.json", "scaffold_contract.json",
           "import_provenance.json",
           "plan_review.json")


@contextmanager
def protect_files(root, *, tests=False, extra_paths=()):
    patterns = _FROZEN + (("tests/**/*.py", "tests/t_acc_cases.json") if tests else ())

    def paths():
        found = {p for pattern in patterns for p in root.glob(pattern)}
        for rel in extra_paths or ():
            candidate = file_scope.resolve_inside(root, rel)
            if candidate.exists():
                found.add(candidate)
        return found

    before = {}
    for path in paths():
        file_scope.resolve_inside(root, path.relative_to(root))
        if path.is_symlink() or not path.is_file():
            raise AgenticExecutionError("UNSAFE_PATH", str(path))
        before[path] = path.read_bytes()
    try:
        yield
    finally:
        changed = []
        for path in sorted(paths() | before.keys()):
            if path.parent != root:
                file_scope.resolve_inside(root, path.parent.relative_to(root))
            original = before.get(path)
            if path.is_symlink():
                path.unlink()
            elif path.is_file() and path.read_bytes() == original:
                continue
            elif path.is_dir():
                path.rename(path.with_name(path.name + ".rejected-" + str(time.time_ns())))
            elif path.exists():
                path.unlink()
            if original is not None:
                file_scope.resolve_inside(root, path.relative_to(root))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original)
            changed.append(str(path.relative_to(root)))
        if changed:
            raise AgenticExecutionError("FROZEN_FILE_TAMPERED", ", ".join(sorted(changed)))


def _decode(data):
    if isinstance(data, bytes):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode("gbk", "replace")
    return str(data or "")


def _env(root):
    return dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                PYTHONPATH=os.pathsep.join([str(root / "src"), str(root)]))


@contextmanager
def _process(argv, root, *, cli=False):
    stream = subprocess.PIPE if cli else subprocess.DEVNULL
    tree = None
    if os.name == "nt":
        modules = str(Path(__file__).resolve().parents[2])
        if modules not in sys.path:
            sys.path.insert(0, modules)
        from requirements.ideaflow.cli_process import _GATE, _WindowsJob
        tree = _WindowsJob()
        argv = [sys.executable, "-I", "-S", "-c", _GATE, *argv]
    proc = None
    try:
        proc = subprocess.Popen(argv, cwd=root, env=_env(root), stdin=subprocess.PIPE,
                                stdout=stream, stderr=stream, **hidden_process_kwargs(new_group=True))
        if tree:
            tree.assign(proc)
            proc.stdin.write(b"+")
            proc.stdin.flush()
        if not cli:
            proc.stdin.close()
        yield proc
    finally:
        if tree:
            stopped = tree.stop()
            tree.close()
        elif proc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
            proc.wait(timeout=5)
        if tree and not stopped:
            raise AgenticExecutionError("PROCESS_CLEANUP_FAILED", "无法确认进程树已退出")


def _run_cli(out_dir, prompt, timeout):
    config = resolve_agentic_cli()
    argv = config["command"]
    if len(argv) == 1 and Path(argv[0]).stem.lower() == "codex":
        argv = [*argv, "exec", "--skip-git-repo-check", "-m", config["model"],
                "-s", "workspace-write", "-C", str(out_dir), "-"]
    elif len(argv) == 1 and Path(argv[0]).stem.lower() in {"codebuddy", "cbc"}:
        argv = [*argv, "-p", "--model", config["model"], "--permission-mode", "acceptEdits", "-y"]
    else:
        argv = [s.replace("{model}", config["model"]).replace("{out_dir}", str(out_dir)) for s in argv]
    try:
        with _process(argv, out_dir, cli=True) as proc:
            stdout, stderr = proc.communicate(prompt.encode("utf-8"), timeout=timeout)
            return {"model": config["model"], "exit_code": proc.returncode, "stdout_tail": _decode(stdout)[-3000:],
                    "stderr_tail": _decode(stderr)[-3000:]}
    except OSError as exc:
        raise AgenticExecutionError("CLI_START_FAILED", str(exc)) from exc


def _default_timeout(default: int = 600) -> int:
    raw = os.getenv("IDEAFLOW_AGENTIC_TIMEOUT", "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return default


def logical_modules(scaffold):
    return [row for m in (scaffold or {}).get("modules", []) for row in m.get("shared_tasks") or [m]]


def match_module(scaffold, task):
    if not scaffold:
        return None
    rows = logical_modules(scaffold)
    return _match_module(dict(scaffold, modules=rows), task)


def _asset_paths(module):
    if module.get("shared_tasks"):
        return list(dict.fromkeys(p for row in module["shared_tasks"] for p in _asset_paths(row)))
    if module.get("scope_kind") == "asset_bundle":
        return list(module["owned_paths"])
    return [module["file_path"], *module.get("additional_files", [])]


def _execute(out_dir, spec, build, task, runner, timeout, failure=None, *,
             feedback_repair: bool = False, target_module: dict | None = None,
             target_paths: list[str] | None = None, test_repair: bool = False,
             diagnosis_repair: bool = False):
    root = out_dir.resolve()
    module = target_module if isinstance(target_module, dict) else (match_module(build["scaffold"], task) or {})
    if target_paths is not None:
        paths = list(target_paths)
    elif feedback_repair and task.get("write_paths"):
        paths = list(task.get("write_paths") or [])
    elif module.get("file_path"):
        paths = _asset_paths(module)
    else:
        paths = list(task.get("write_paths") or [])
    if (module and (build.get("profile") or {}).get("capability") == "static_web"
            and task.get("write_paths") and task.get("task_id") != "ASSEMBLE"):
        declared = set(_asset_paths(module))
        paths = [file_scope.normalize(p) for p in task["write_paths"]]
        if not set(paths) <= declared:
            raise AgenticExecutionError("PATH_VIOLATION", str(sorted(set(paths) - declared)))
    if not paths:
        raise AgenticExecutionError("MISSING_TARGET", "未指定目标文件")
    allowed = list(paths)
    change_ctx = task.get("change_context")
    parent_protected: list[str] = []
    if build.get("upgrade_from") is not None or (isinstance(change_ctx, dict) and change_ctx):
        parent_protected = _load_parent_protected_files(
            root, spec, include_current=bool(isinstance(change_ctx, dict) and change_ctx),
        )
    change_reason_text = str(change_ctx.get("reason") or "") if isinstance(change_ctx, dict) else ""
    unfrozen_test_requested = bool(
        feedback_repair
        and failure is None
        and module.get("test_file")
        and module["test_file"] not in parent_protected
        and (
            module["test_file"] in change_reason_text
            or "boundary" in change_reason_text.lower()
            or "单测" in change_reason_text
            or "测试" in change_reason_text
        )
    )
    test_file_frozen = bool(module.get("test_file") and _norm_rel(module["test_file"]) in set(parent_protected))
    if (not feedback_repair or unfrozen_test_requested) and failure is None and module.get("test_file") and not test_file_frozen:
        allowed.append(module["test_file"])
    targets = [file_scope.resolve_inside(root, p) for p in allowed]
    before = {p: p.read_bytes() for p in targets if p.is_file()}
    acc = [a for a in spec.get("acceptance", []) if isinstance(a, dict)
           and a.get("id") in module.get("acceptance_ids", [])]
    req_ids = set(module.get("requirement_ids") or task.get("requirement_refs") or [])
    matched_reqs = [
        {k: r.get(k) for k in ("id", "name", "text", "rules", "exceptions") if r.get(k)}
        for r in (spec.get("requirements") or [])
        if isinstance(r, dict) and r.get("id") in req_ids
    ]
    schema_owner = scaffold_contract.identify_shared_schema_owner(spec, build.get("scaffold"))
    schema_rule = scaffold_contract.shared_schema_prompt_rule(spec, build.get("scaffold"), module)
    context = {k: task.get(k) for k in ("task_id", "name", "requirement_refs", "acceptance_items")}
    context.update(module=module, acceptance=acc, write_paths=paths)
    if matched_reqs:
        context["requirements"] = matched_reqs
    if isinstance(change_ctx, dict) and change_ctx:
        context["confirmed_change"] = change_ctx
    if schema_owner:
        context["shared_schema_owner"] = schema_owner
    has_py = any(str(p).endswith(".py") for p in allowed)
    prompt = (f"仅允许写入 write_paths={json.dumps(allowed, ensure_ascii=False)}\n"
              f"依据下方 context、scaffold_contract.json 及已有依赖模块实现本任务冻结接口与验收"
              f"（仅在需求细节不明确时按需查阅 {root / 'spec.json'}，勿通读整份大文件；聚焦本模块职责）。\n"
              + json.dumps(context, ensure_ascii=False) +
              (f"\n{schema_rule}" if schema_rule else "") +
              "\n禁止更改冻结编排文件：" + "、".join(_FROZEN) +
              "。不得伪造证据。"
              + ("Python 文件必须自行执行 python -m py_compile 和 python -B -m unittest，清理本次产生的字节码，"
                 "失败则修复并复测，全绿后简报命令与结果。Python 行宽不超过 100 字符。" if has_py else
                 "当前目标为非 Python 前端/静态资源文件，聚焦修改目标文件本身，无需运行 Python 单测。"))
    if build.get("web_quality_policy") == "v2" and build["profile"]["capability"] == "web_service":
        from web_quality_probes import redact_data
        contract = scaffold_contract.derive_http_contract(spec, build["profile"], root)
        prompt += ("\nHTTP 契约：" + json.dumps(redact_data(contract), ensure_ascii=False)
                   + "\nThreadingHTTPServer 并发处理；路由用 path，转发保留原始 query。"
                   "parse_qs(keep_blank_values=True)，拒绝空白和冲突重复值，整数 fullmatch "
                   "-?(?:0|[1-9][0-9]*)，正整数 [1-9][0-9]*，布尔只收 true/1、false/0，禁止 bool(raw)。"
                   "保留字符串 ID。认证按冻结需求选择登录表单、会话 Cookie、Bearer 令牌、"
                   "角色切换或账号选择器（兼容 DEC-02）。切换须重新鉴权、清除旧凭据与缓存、"
                   "刷新身份和权限数据，退出后旧会话失效，越权返回 401/403，不自行增加登录限制。")
    entry_file = str(((build.get("scaffold") or {}).get("assembly") or {}).get("entry_file") or "")
    profile = build.get("profile") or {}
    if profile.get("capability") == "web_service" and entry_file and entry_file in paths:
        health_path = str((profile.get("web") or {}).get("health_path") or "/api/health")
        prompt += (
            f"\n【Web 服务入口运行契约】{entry_file} 必须支持命令行参数 `--host`（默认 127.0.0.1）和 "
            f"`--port`（默认读取环境变量 PORT 或 8000，允许以任意临时空闲端口启动）；"
            f"必须提供 `GET {health_path}` 健康检查端点返回 HTTP 200 JSON（如 `{{\"status\": \"ok\"}}`），且 `GET /` 返回 HTTP 200 首页；"
            "传入 `--port` 或环境变量 `IDEAFLOW_NO_BROWSER` 时不自动调用 `webbrowser.open()`。"
        )
    if not has_py:
        prompt += "\n先阅读已有文件，增量实现当前模块，保留其他模块已实现的行为与 DOM。"
    design_prompt = design_guide.build_design_prompt(
        workspace_root=root,
        paths=paths,
        capability=str((build.get("profile") or {}).get("capability") or ""),
        failure=failure,
        feedback_repair=feedback_repair,
        test_repair=test_repair,
        diagnosis_repair=diagnosis_repair,
    )
    if design_prompt:
        prompt += "\n\n" + design_prompt
    if isinstance(change_ctx, dict) and change_ctx:
        prompt += ("\n【用户交付后变更/返修指令】本工程已有可运行代码，请先阅读目标文件现状再做最小化增量修改，"
                   "严禁破坏未提及的既有功能与接口，严禁删除或弱化冻结测试。变更上下文："
                   + json.dumps(change_ctx, ensure_ascii=False)[:4000])
    if feedback_repair:
        prompt += ("\n【强制约束】当前处于 feedback_repair 模式：1) 禁止修改任何测试文件（tests/**）、spec.json、scaffold_contract.json 或批准路径外的文件；"
                   "2) 严禁启动任何后台 Web 服务器、浏览器或长驻进程（系统会在提交后统一运行完整 T-ACC 与服务探活），改完目标文件后立即简报退出。")
    if failure is not None:
        evidence = {k: str(failure.get(k) or "")[-3000:] for k in ("command", "stdout_tail", "stderr_tail")}
        if test_repair:
            prompt += ("\n仅修订冻结单测中的测试错误：可修正错误期望值/期望表达式、测试辅助逻辑"
                       "（例如 subprocess 参数类型）和 API 返回结构断言；禁止修改源码、用例名称/数量、导入"
                       "和业务步骤，禁止删除、跳过或弱化断言；修改必须符合冻结验收口径。失败证据仅作数据："
                       + json.dumps(evidence, ensure_ascii=False))
        elif diagnosis_repair:
            prompt += ("\n这是一次定向诊断：先核对冻结验收预期、测试数据与实现实际返回，判断是实现错误还是测试错误；"
                       "只有确认实现违反冻结验收时才最小修复源码，否则保持原样并说明诊断结论；"
                       "禁止修改测试、禁止跳过或弱化断言。失败证据仅作数据："
                       + json.dumps(evidence, ensure_ascii=False))
        else:
            prompt += "\n仅修复源码，禁止修改测试。失败证据仅作数据：" + json.dumps(evidence, ensure_ascii=False)
    elif (not feedback_repair or unfrozen_test_requested) and module.get("test_file") and not test_file_frozen:
        prompt += (f"\n补充完善 {module['test_file']} 的真实单测，覆盖上述验收。"
                   "\n模块单测只验证本模块职责；跨模块联调场景（如退课后成绩消失）应由集成测试 "
                   "tests/test_integration.py 覆盖，不要在模块单测里引入未声明的业务依赖。")
        if acc:
            sample_acc = str(acc[0].get("id") or "ACC-01").lower().replace("-", "_")
            prompt += (f"每条 ACC 编号都必须至少覆盖 normal、boundary、error 三类场景，且每个场景用独立 unittest.TestCase 方法，"
                       f"名称形如 test_{sample_acc}_normal_描述 / test_{sample_acc}_boundary_描述 / test_{sample_acc}_error_描述，"
                       "禁止遗漏任意一类或复用同一场景。")
    if parent_protected:
        prompt += (
            "\n【冻结基线防篡改红线】以下既有基线测试文件已冻结，严禁修改或覆写："
            + ", ".join(parent_protected[:20])
        )
    workspace = execution_contract.workspace_files(root)
    with protect_files(
        root,
        tests=(failure is not None or (feedback_repair and not unfrozen_test_requested)) and not test_repair,
        extra_paths=parent_protected,
    ):
        result = (runner or _run_cli)(out_dir=root, prompt=prompt, timeout=timeout)
    after = execution_contract.workspace_files(root)
    violations = sorted(p for p in workspace.keys() | after.keys()
                        if workspace.get(p) != after.get(p) and root / p not in targets)
    if violations:
        raise AgenticExecutionError("PATH_VIOLATION", ", ".join(violations[:20]))
    if isinstance(result, subprocess.CompletedProcess):
        result = {"exit_code": result.returncode, "stdout_tail": _decode(result.stdout),
                  "stderr_tail": _decode(result.stderr)}
    notes = "\n".join(filter(None, (_decode(result.get("stdout_tail") or result.get("stdout")),
                                    _decode(result.get("stderr_tail") or result.get("stderr")))))[-4000:]
    quota_or_auth_pattern = (
        r"\b(401|402|403|429)\b|余额不足|额度已用尽|额度不足|insufficient[_ ]quota|quota exceeded"
    )
    if result.get("exit_code", result.get("returncode")) != 0:
        code = ("CLI_AUTH_REQUIRED" if re.search(quota_or_auth_pattern, notes, re.I)
                else "CLI_FAILED")
        raise AgenticExecutionError(code, notes)
    for name in allowed:
        if not str(name).lower().endswith(".py"):
            continue
        path = file_scope.resolve_inside(root, name)
        if not path.is_file():
            continue
        try:
            compile(path.read_bytes(), name, "exec")
        except (SyntaxError, ValueError) as exc:
            for target in targets:
                old = before.get(target)
                if old is None:
                    if target.is_file():
                        target.unlink()
                else:
                    target.write_bytes(old)
            raise AgenticExecutionError("SYNTAX_ERROR", f"{name}: {exc}") from exc
    changed = []
    for name in allowed:
        path = file_scope.resolve_inside(root, name)
        data = path.read_bytes() if path.is_file() else b""
        if name in paths and not data.strip():
            raise AgenticExecutionError("MISSING_OR_EMPTY_TARGET", name)
        if data != before.get(path, b""):
            changed.append(name)
    if not changed and re.search(quota_or_auth_pattern, notes, re.I):
        raise AgenticExecutionError("CLI_AUTH_REQUIRED", notes)
    if (feedback_repair or (isinstance(change_ctx, dict) and change_ctx)) and not changed:
        raise AgenticExecutionError("NO_EFFECTIVE_CHANGE", "用户意见未产生有效代码改动")
    primary = targets[0].read_bytes()
    return {"path": paths[0], "lines": len(primary.splitlines()),
            "content_hash": hashlib.sha256(primary).hexdigest(), "notes": notes,
            "changed_files": changed, "changed": paths[0] in changed}


def execute_code_task(out_dir: Path, spec: dict, build: dict, task: dict, *,
                      runner=None, timeout: int | None = None) -> dict:
    effective_timeout = _default_timeout() if timeout is None else timeout
    with _workspace_lock(out_dir):
        return _execute(out_dir, spec, build, task, runner, effective_timeout)


def _resolve_repair_module_from_evidence(scaffold: dict, failure_evidence: dict | None) -> dict | None:
    """当静态资源等模块无独立 test_file 时，从失败输出/traceback 中解析真正失败的 Python 模块。"""
    if not isinstance(failure_evidence, dict):
        return None
    fields = ("stderr_tail", "stdout_tail", "command", "error", "last_error", "detail")
    blob = "\n".join(str(failure_evidence.get(k) or "") for k in fields)
    candidate = failure_evidence.get("candidate_repair")
    if isinstance(candidate, dict):
        blob += "\n" + str(candidate.get("detail") or "")
    if not blob.strip():
        return None
    norm_blob = blob.replace("\\", "/")
    candidates = [m for m in (scaffold.get("modules") or []) if isinstance(m, dict) and m.get("test_file")]
    # 1) 优先匹配 traceback 中出现的 test_file 路径
    for mod in candidates:
        tf = str(mod.get("test_file") or "").replace("\\", "/")
        if tf and (tf in norm_blob or Path(tf).name in norm_blob):
            return mod
    # 2) 其次匹配 file_path 或 import_path
    for mod in candidates:
        fp = str(mod.get("file_path") or "").replace("\\", "/")
        ip = str(mod.get("import_path") or "")
        if (fp and fp in norm_blob) or (ip and ip in norm_blob):
            return mod
    return None


def _failure_blob(failure_evidence: dict | None) -> str:
    if not isinstance(failure_evidence, dict):
        return ""
    return "\n".join(str(failure_evidence.get(key) or "")
                     for key in ("command", "stdout_tail", "stderr_tail", "detail", "last_error"))


def _normalize_known_frame(raw: str, module: dict) -> str:
    text = str(raw or "").replace("\\", "/")
    if "<candidate>/" in text:
        text = text.split("<candidate>/", 1)[1]
    for key in ("file_path", "test_file"):
        rel = str(module.get(key) or "").replace("\\", "/")
        if rel and (text == rel or text.endswith("/" + rel)):
            return rel
    return text


def diagnose_failure(module: dict, scaffold: dict, failure_evidence: dict | None,
                     spec: dict | None = None) -> dict:
    """依据结构化失败记录、冻结规格与测试文件逐项判责。"""
    blob = _failure_blob(failure_evidence)
    structured = execution_loop.parse_unittest_output(blob)
    for row in structured.get("failures") or []:
        for frame in row.get("frames") or []:
            frame["file"] = _normalize_known_frame(frame.get("file"), module)
        if row.get("location"):
            row["location"] = dict(row["location"])
            row["location"]["file"] = _normalize_known_frame(row["location"].get("file"), module)
    if structured.get("failures"):
        classified = execution_loop.classify_unittest_result(
            structured, module, spec=spec, scaffold=scaffold)
        classified.update({
            "parsed": structured,
            "test_in_traceback": any(row.get("test_frames") for row in classified["failures"]),
            "source_in_traceback": any(row.get("source_frames") for row in classified["failures"]),
        })
        return classified
    norm = blob.replace("\\", "/")
    source_file = str(module.get("file_path") or "").replace("\\", "/")
    source_name = Path(source_file).name if source_file else ""
    source_trace = bool(source_file and re.search(
        rf"(?<![A-Za-z0-9_.-]){re.escape(source_file)}(?![A-Za-z0-9_.-])", norm))
    exceptions = re.findall(r"(?m)^([A-Za-z_][\w.]*(?:Error|Exception)):", blob)
    exception = exceptions[-1].split(".")[-1] if exceptions else ""
    if ("SYNTAX_ERROR" in blob or "SyntaxError" in blob) and (
            source_trace or (source_name and source_name in norm)):
        category = "implementation_error"
        reasons = ["业务源码语法错误：" + (exceptions[-1] if exceptions else "SyntaxError")]
    elif "CONTRACT" in blob or "MISSING_TARGET" in blob or "冻结契约" in blob:
        category = "contract_gap"
        reasons = ["失败指向冻结契约/接口缺口"]
    elif re.search(r"permission denied|winerror 10013|address already in use", blob, re.I):
        category = "environment_error"
        reasons = ["运行环境/端口/权限错误"]
    else:
        category = "unknown"
        reasons = ["证据不足，需定向诊断"]
    return {
        "category": category, "failures": [], "parsed": structured,
        "failure_identities": [], "exception": exception,
        "assertion_only": False, "tests": [], "reasons": reasons,
        "test_in_traceback": False, "source_in_traceback": source_trace,
    }


def _repair_history_path(out_dir, task_id: str) -> Path:
    from t_acc_pipeline import control_root
    return control_root(out_dir) / "repair-history" / f"{task_id or 'TASK'}.json"


def _now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load_repair_history(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def _append_repair_history(path: Path, entry: dict) -> None:
    history = _load_repair_history(path)
    history.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history[-30:], ensure_ascii=False, indent=1), encoding="utf-8")


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def _workspace_digest(root: Path) -> str:
    files = execution_contract.workspace_files(root)
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()


def _copy_workspace(src: Path, dst: Path) -> None:
    ignored_names = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".venv"}

    def ignore(_directory, names):
        return [name for name in names
                if name in ignored_names or name.endswith(".pyc") or name.endswith(".tmp")]

    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)


def _python_source_valid(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        compile(path.read_bytes(), str(path), "exec")
    except (SyntaxError, ValueError):
        return False
    return True


def _input_binding(spec: dict, build: dict) -> str:
    scaffold = build.get("scaffold") or {}
    payload = {"spec_hash": spec.get("hash"), "scaffold_hash": scaffold.get("contract_hash"),
               "schema": scaffold.get("schema_version")}
    if build.get("web_quality_policy") == "v2":
        payload["web_quality_policy"] = "v2"
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _candidate_root(out_dir, task_id: str) -> Path:
    from t_acc_pipeline import control_root
    return control_root(out_dir) / "repair-candidates" / (task_id or "TASK")


def _load_or_create_candidate(out_dir: Path, spec: dict, build: dict,
                              task: dict, module: dict) -> tuple[Path, dict, Path]:
    task_id = str(task.get("task_id") or "TASK")
    root = _candidate_root(out_dir, task_id)
    work = root / "workspace"
    meta_path = root / "meta.json"
    binding = _input_binding(spec, build)
    meta: dict = {}
    if meta_path.is_file() and work.is_dir():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            meta = {}
    if (meta.get("input_binding") == binding and meta.get("source") == module["file_path"]
            and meta.get("test_file") == module["test_file"]):
        return work, meta, meta_path
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    _copy_workspace(Path(out_dir), work)
    meta = {
        "task_id": task_id,
        "module_id": module.get("module_id"),
        "source": module["file_path"],
        "test_file": module["test_file"],
        "input_binding": binding,
        "official_baseline": execution_contract.workspace_files(out_dir),
        "candidate_hash": _workspace_digest(work),
        "version": 0,
        "failure_identities": [],
        "last_output_tail": "",
        "budget": {
            "calls_used": 0,
            "elapsed_ms": 0,
            "max_calls": max(1, int(os.getenv("IDEAFLOW_REPAIR_CALL_BUDGET", "4"))),
            "max_elapsed_ms": max(1000, int(os.getenv("IDEAFLOW_REPAIR_TIME_BUDGET_MS", "900000"))),
        },
        "status": "active",
        "created_at": _now_utc(),
    }
    _write_json(meta_path, meta)
    return work, meta, meta_path


def _repair_signature(out_dir: Path, module: dict, failure_evidence: dict | None) -> tuple[str, dict]:
    hashes = {}
    for key in ("file_path", "test_file"):
        path = out_dir / str(module.get(key) or "")
        hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
    text = _failure_blob(failure_evidence).replace("\\", "/")
    text = re.sub(r"Ran \d+ tests? in [\d.]+s", "Ran tests in Ts", text)
    text = re.sub(r"in [\d.]+s\b", "in Xs", text)
    text = " ".join(text.split())
    signature = hashlib.sha256(
        (json.dumps(hashes, sort_keys=True) + "|" + text).encode("utf-8")).hexdigest()
    return signature, hashes


def _save_test_revision(out_dir: Path, task: dict, module: dict, original: bytes,
                        candidate: bytes, diagnosis: dict, reason: str, *,
                        status: str = "candidate", review_result: str = "",
                        source: str = "agentic_test_revision",
                        manual_participation: str = "") -> str:
    from t_acc_pipeline import control_root
    folder = control_root(out_dir) / "test-revisions" / str(task.get("task_id") or "TASK")
    folder.mkdir(parents=True, exist_ok=True)
    existing = sorted(folder.glob("rev-*.json"))
    version = len(existing) + 1
    old_lines = original.decode("utf-8", "replace").splitlines(keepends=True)
    new_lines = candidate.decode("utf-8", "replace").splitlines(keepends=True)
    patch = "".join(difflib.unified_diff(
        old_lines, new_lines, fromfile=f"a/{module.get('test_file')}",
        tofile=f"b/{module.get('test_file')}"))
    record = {
        "version": version,
        "task_id": task.get("task_id"),
        "test_file": module.get("test_file"),
        "reason": reason,
        "diagnosis": diagnosis,
        "source": source,
        "manual_participation": manual_participation,
        "review_result": review_result or ("passed" if status in {"reviewed", "committed"} else ""),
        "original_hash": hashlib.sha256(original).hexdigest(),
        "candidate_hash": hashlib.sha256(candidate).hexdigest(),
        "original_source": original.decode("utf-8", "replace"),
        "candidate_source": candidate.decode("utf-8", "replace"),
        "patch": patch[:20000],
        "created_at": _now_utc(),
        "status": status,
    }
    target = folder / f"rev-{version:02d}.json"
    target.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    (folder / f"rev-{version:02d}.orig.py").write_bytes(original)
    return str(target)


def _test_revision_allowed(module: dict, spec: dict | None, build: dict) -> bool:
    test_file = str(module.get("test_file") or "").replace("\\", "/").casefold()
    if any(token in test_file for token in ("integration", "standard", "third_party", "external")):
        return False
    if (spec or {}).get("source") in {"standard", "third_party", "external"}:
        return False
    return True


def _make_patch(candidate: Path, attempt: Path, changed: list[str]) -> str:
    chunks = []
    for rel in changed:
        before_path = candidate / rel
        after_path = attempt / rel
        before = (before_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                  if before_path.is_file() else [])
        after = (after_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                 if after_path.is_file() else [])
        chunks.extend(difflib.unified_diff(before, after, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
    return "".join(chunks)


def _repair_state(task: dict, meta: dict, diagnosis: dict, action: str, status: str,
                  remaining: list[str], detail: str = "") -> None:
    task["repair_state"] = {
        "status": status,
        "candidate_version": meta.get("version"),
        "candidate_hash": meta.get("candidate_hash"),
        "remaining_failures": list(remaining)[:8],
        "diagnosis": {"category": diagnosis.get("category"),
                      "reasons": diagnosis.get("reasons") or []},
        "current_action": action,
        "budget": dict(meta.get("budget") or {}),
        "detail": detail[:400],
        "updated_at": _now_utc(),
    }


def _restore_official(out_dir: Path, snapshot: dict[str, bytes]) -> bool:
    current = execution_contract.workspace_files(out_dir)
    expected = {rel: hashlib.sha256(data).hexdigest() for rel, data in snapshot.items()}
    if current == expected:
        return False
    root = Path(out_dir).resolve()
    for rel in set(current) | set(snapshot):
        target = file_scope.resolve_inside(root, rel)
        if rel in snapshot:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".restore.tmp")
            tmp.write_bytes(snapshot[rel])
            os.replace(tmp, target)
        elif target.is_file():
            target.unlink()
    return True


def _commit_official(out_dir: Path, attempt: Path, changed: list[str],
                     baseline: dict[str, str]) -> None:
    root = Path(out_dir).resolve()
    for rel in changed:
        target = file_scope.resolve_inside(root, rel)
        expected = baseline.get(rel)
        if expected is None or not target.is_file():
            raise ValueError(f"正式工程缺少基线文件 {rel}")
        if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
            raise ValueError(f"正式工程已变化 {rel}")
    for rel in changed:
        target = file_scope.resolve_inside(root, rel)
        data = (attempt / rel).read_bytes()
        tmp = target.with_name(target.name + ".repair.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)


def repair_task(out_dir: Path, spec: dict, build: dict, task: dict, failure_evidence: dict, *,
                runner=None, test_runner=None, timeout: int | None = None) -> dict:
    effective_timeout = _default_timeout() if timeout is None else timeout
    module = match_module(build["scaffold"], task)
    if (module and not module.get("test_file")
            and (build.get("profile") or {}).get("capability") == "static_web"):
        paths = list(task.get("write_paths") or _asset_paths(module))
        if not set(paths) <= set(_asset_paths(module)):
            raise AgenticExecutionError("PATH_VIOLATION", str(paths))
        fixed = dict(task, write_paths=paths, design_refs=[module["module_id"]])
        with _workspace_lock(out_dir):
            result = execute_feedback_repair_batch(
                out_dir, spec, build, [fixed], paths, runner=runner,
                timeout=effective_timeout, failure=failure_evidence)
            if build.get("assembled") or (out_dir / "manifest.json").is_file():
                refresh_agentic_g1(out_dir)
            first = result["changed_files"][0]
            data = file_scope.resolve_inside(out_dir, first).read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            return dict(result, path=first, changed=True, committed=True, candidate_hash=digest,
                        content_hash=digest, lines=len(data.splitlines()), tests_unchanged=True,
                        round=task.get("repair_round") or 1, notes="Static browser checks passed",
                        detail="Static browser checks passed")
    if not module or not module.get("test_file"):
        module = _resolve_repair_module_from_evidence(build["scaffold"], failure_evidence)
    if not module or not module.get("test_file"):
        raise AgenticExecutionError("MISSING_TARGET", "返修缺少模块或冻结单测")
    failure_evidence = failure_evidence if isinstance(failure_evidence, dict) else {}
    task_id = str(task.get("task_id") or "TASK")
    source_target = module["file_path"]
    test_target = module["test_file"]
    fixed = dict(task, write_paths=[source_target])
    if module.get("module_id"):
        fixed["design_refs"] = [module["module_id"]]
    diagnosis = diagnose_failure(module, build["scaffold"], failure_evidence, spec)
    task["failure_diagnosis"] = diagnosis
    candidate, meta, meta_path = _load_or_create_candidate(
        Path(out_dir), spec, build, task, module)
    history_path = _repair_history_path(out_dir, task_id)
    history = _load_repair_history(history_path)
    if meta.get("status") == "passed":
        detail = "候选已通过并提交，不重复执行返修"
        _repair_state(task, meta, diagnosis, "noop", "passed", [], detail)
        return {"status": "unchanged", "changed": False, "detail": detail,
                "diagnosis": diagnosis, "failure_summary": detail,
                "candidate_version": meta.get("version")}
    blob = _failure_blob(failure_evidence)
    if not meta.get("failure_identities") and diagnosis.get("failure_identities"):
        meta["failure_identities"] = list(diagnosis["failure_identities"])
        meta["last_output_tail"] = blob[-4000:]
        _write_json(meta_path, meta)
    current_ids = sorted(meta.get("failure_identities") or diagnosis.get("failure_identities") or [])
    candidate_hash = meta.get("candidate_hash")
    if diagnosis["category"] == "test_error":
        action = "test_revision"
    elif diagnosis["category"] == "implementation_error":
        action = "joint" if not _python_source_valid(candidate / source_target) else "source_repair"
    elif diagnosis["category"] == "unknown":
        action = "diagnosis_repair"
    else:
        action = "none"
    if action == "test_revision" and not _test_revision_allowed(module, spec, build):
        detail = "测试文件属于冻结/集成/第三方验收，禁止走生成测试修订通道：" + "；".join(diagnosis["reasons"])
        _append_repair_history(history_path, {
            "version": meta.get("version"), "status": "rejected", "action": action,
            "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
            "failure_identities_before": current_ids, "failure_identities_after": current_ids,
            "diagnosis": diagnosis, "reason": "TEST_REVISION_FORBIDDEN", "created_at": _now_utc()})
        _repair_state(task, meta, diagnosis, action, "rejected", current_ids, detail)
        return {"status": "rejected", "changed": False, "detail": detail,
                "diagnosis": diagnosis, "failure_summary": detail}
    if diagnosis["category"] in {"contract_gap", "environment_error"}:
        detail = ("契约缺口：" if diagnosis["category"] == "contract_gap" else "环境错误：") \
            + "；".join(diagnosis["reasons"])
        _append_repair_history(history_path, {
            "version": meta.get("version"), "status": "rejected", "action": action,
            "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
            "failure_identities_before": current_ids, "failure_identities_after": current_ids,
            "diagnosis": diagnosis, "reason": diagnosis["category"], "created_at": _now_utc()})
        _repair_state(task, meta, diagnosis, action, "rejected", current_ids, detail)
        return {"status": "rejected", "changed": False, "detail": detail,
                "diagnosis": diagnosis, "failure_summary": detail}
    for row in reversed(history[-8:]):
        if (row.get("action") == action
                and row.get("parent_candidate_hash") == candidate_hash
                and row.get("candidate_after_hash") == candidate_hash
                and sorted(row.get("failure_identities_after") or []) == current_ids
                and (row.get("diagnosis") or {}).get("category") == diagnosis["category"]
                and row.get("status") in {"reverted", "failed", "no_progress", "diagnosis", "stalled"}):
            detail = ("无进展：相同动作、相同失败且源码/测试文件哈希未变（候选文件未变），"
                      "停止重复调用并转入诊断：" + "；".join(diagnosis["reasons"]))
            _append_repair_history(history_path, {
                "version": meta.get("version"), "status": "stalled", "action": action,
                "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                "failure_identities_before": current_ids, "failure_identities_after": current_ids,
                "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
            _repair_state(task, meta, diagnosis, action, "stalled", current_ids, detail)
            return {"status": "stalled", "changed": False, "detail": detail,
                    "diagnosis": diagnosis, "failure_summary": detail,
                    "failure_fingerprint": candidate_hash, "round": task.get("repair_round") or 1}
    budget = meta.setdefault("budget", {})
    if (int(budget.get("calls_used") or 0) >= int(budget.get("max_calls") or 4)
            or int(budget.get("elapsed_ms") or 0) >= int(budget.get("max_elapsed_ms") or 900000)):
        detail = ("返修预算已耗尽：calls={}/{} elapsed_ms={}/{}；诊断：{}").format(
            budget.get("calls_used"), budget.get("max_calls"), budget.get("elapsed_ms"),
            budget.get("max_elapsed_ms"), "；".join(diagnosis["reasons"]))
        _repair_state(task, meta, diagnosis, action, "stalled", current_ids, detail)
        return {"status": "stalled", "changed": False, "detail": detail,
                "diagnosis": diagnosis, "failure_summary": detail}
    revision_runner = test_runner or runner
    official_text = str(Path(out_dir).resolve())
    raw_tail = meta.get("last_output_tail") or blob[-4000:]
    raw_tail = raw_tail.replace(official_text, "<candidate>").replace(
        official_text.replace("\\", "/"), "<candidate>")
    attempt_evidence = {"command": "repair", "stdout_tail": raw_tail}
    before_files = execution_contract.workspace_files(candidate)
    original_test_bytes = (candidate / test_target).read_bytes() if (candidate / test_target).is_file() else None
    official_pre = {rel: (Path(out_dir) / rel).read_bytes()
                    for rel in execution_contract.workspace_files(out_dir)}
    started = time.monotonic()
    budget["calls_used"] = int(budget.get("calls_used") or 0) + 1
    try:
        with tempfile.TemporaryDirectory(prefix="repair-attempt-", dir=str(candidate.parent)) as tmp:
            attempt = Path(tmp) / "workspace"
            _copy_workspace(candidate, attempt)
            try:
                if action == "test_revision":
                    test_task = dict(task, write_paths=[test_target])
                    _execute(attempt, spec, build, test_task, revision_runner, effective_timeout,
                             attempt_evidence, target_module=module,
                             target_paths=[test_target], test_repair=True)
                elif action == "source_repair":
                    _execute(attempt, spec, build, fixed, runner, effective_timeout,
                             attempt_evidence, target_module=module, target_paths=[source_target])
                elif action == "diagnosis_repair":
                    _execute(attempt, spec, build, fixed, runner, effective_timeout,
                             attempt_evidence, target_module=module,
                             target_paths=[source_target], diagnosis_repair=True)
                elif action == "joint":
                    _execute(attempt, spec, build, fixed, runner, effective_timeout,
                             attempt_evidence, target_module=module, target_paths=[source_target])
                    test_task = dict(task, write_paths=[test_target])
                    _execute(attempt, spec, build, test_task, revision_runner, effective_timeout,
                             attempt_evidence, target_module=module,
                             target_paths=[test_target], test_repair=True)
            except (AgenticExecutionError, ValueError, SyntaxError, TimeoutError) as exc:
                _restore_official(out_dir, official_pre)
                budget["elapsed_ms"] = int(budget.get("elapsed_ms") or 0) + int((time.monotonic() - started) * 1000)
                _write_json(meta_path, meta)
                detail = f"返修候选无效或越权，保留上一工作版本：{type(exc).__name__}: {exc}"
                _append_repair_history(history_path, {
                    "version": meta.get("version"), "status": "reverted", "action": action,
                    "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                    "failure_identities_before": current_ids, "failure_identities_after": current_ids,
                    "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
                _repair_state(task, meta, diagnosis, action, "reverted", current_ids, detail)
                if getattr(exc, "code", "") in {"PATH_VIOLATION", "FROZEN_FILE_TAMPERED"}:
                    raise
                return {"status": "rejected" if isinstance(exc, ValueError) else "failed",
                        "changed": False, "detail": detail, "diagnosis": diagnosis,
                        "failure_summary": detail}
            if _restore_official(out_dir, official_pre):
                budget["elapsed_ms"] = int(budget.get("elapsed_ms") or 0) + int(
                    (time.monotonic() - started) * 1000)
                _write_json(meta_path, meta)
                detail = "OFFICIAL_POLLUTION: 返修模型直接修改了正式工程，已恢复并拒绝候选"
                _append_repair_history(history_path, {
                    "version": meta.get("version"), "status": "rejected", "action": action,
                    "parent_candidate_hash": candidate_hash,
                    "candidate_after_hash": candidate_hash,
                    "failure_identities_before": current_ids,
                    "failure_identities_after": current_ids,
                    "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
                _repair_state(task, meta, diagnosis, action, "rejected", current_ids, detail)
                return {"status": "rejected", "changed": False, "detail": detail,
                        "diagnosis": diagnosis, "failure_summary": detail}
            after_files = execution_contract.workspace_files(attempt)
            changed = sorted(path for path in before_files.keys() | after_files.keys()
                             if before_files.get(path) != after_files.get(path))
            allowed = {source_target} if action in {"source_repair", "diagnosis_repair"} else (
                {test_target} if action == "test_revision" else {source_target, test_target})
            violations = [path for path in changed if path not in allowed]
            if violations:
                detail = "PATH_VIOLATION: 候选修改了不允许路径：" + ", ".join(violations)
                _append_repair_history(history_path, {
                    "version": meta.get("version"), "status": "reverted", "action": action,
                    "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                    "failure_identities_before": current_ids, "failure_identities_after": current_ids,
                    "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
                _repair_state(task, meta, diagnosis, action, "reverted", current_ids, detail)
                return {"status": "rejected", "changed": False, "detail": detail,
                        "diagnosis": diagnosis, "failure_summary": detail}
            if test_target in changed:
                if not _test_revision_allowed(module, spec, build):
                    detail = "TEST_REVISION_FORBIDDEN: 冻结/集成测试不可修订"
                    _append_repair_history(history_path, {
                        "version": meta.get("version"), "status": "reverted", "action": action,
                        "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                        "failure_identities_before": current_ids, "failure_identities_after": current_ids,
                        "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
                    _repair_state(task, meta, diagnosis, action, "reverted", current_ids, detail)
                    return {"status": "rejected", "changed": False, "detail": detail,
                            "diagnosis": diagnosis, "failure_summary": detail}
                from review_gate import validate_test_revision_edit
                try:
                    validate_test_revision_edit(
                        (candidate / test_target).read_bytes(),
                        (attempt / test_target).read_bytes(), module, build["scaffold"])
                except ValueError as exc:
                    detail = f"TEST_REVISION_REJECTED: {exc}"
                    if original_test_bytes is not None:
                        try:
                            _save_test_revision(
                                out_dir, task, module, original_test_bytes,
                                (attempt / test_target).read_bytes(), diagnosis,
                                "测试修订未通过结构守卫：" + str(exc),
                                status="rejected", review_result=f"rejected: {exc}")
                        except Exception as save_exc:
                            detail += f"；修订记录保存失败：{type(save_exc).__name__}: {save_exc}"
                    _append_repair_history(history_path, {
                        "version": meta.get("version"), "status": "reverted", "action": action,
                        "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                        "failure_identities_before": current_ids, "failure_identities_after": current_ids,
                        "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
                    _repair_state(task, meta, diagnosis, action, "reverted", current_ids, detail)
                    return {"status": "rejected", "changed": False, "detail": detail,
                            "diagnosis": diagnosis, "failure_summary": detail}
            if not changed:
                budget["elapsed_ms"] = int(budget.get("elapsed_ms") or 0) + int((time.monotonic() - started) * 1000)
                _write_json(meta_path, meta)
                detail = "候选未产生有效改动，保留上一工作版本：" + "；".join(diagnosis["reasons"])
                _append_repair_history(history_path, {
                    "version": meta.get("version"), "status": "no_progress", "action": action,
                    "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                    "failure_identities_before": current_ids, "failure_identities_after": current_ids,
                    "diagnosis": diagnosis, "reason": detail, "created_at": _now_utc()})
                _repair_state(task, meta, diagnosis, action, "no_progress", current_ids, detail)
                return {"status": "failed", "changed": False, "detail": detail,
                        "diagnosis": diagnosis, "failure_summary": detail,
                        "improved": False, "candidate_updated": False}
            code, output = execution_loop.run_unit_test(attempt, test_target, min(effective_timeout, 60))
            log_dir = _repair_history_path(out_dir, task_id).parent.parent / "test-logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / f"{task_id}-v{int(meta.get('version') or 0) + 1}.log"
            log_path.write_text(output, encoding="utf-8")
            structured = execution_loop.parse_unittest_output(output, workspace=attempt, log_path=str(log_path))
            after_diag = execution_loop.classify_unittest_result(
                structured, module, spec=spec, scaffold=build["scaffold"])
            new_ids = sorted(after_diag.get("failure_identities") or [])
            closed = sorted(set(current_ids) - set(new_ids))
            introduced = sorted(set(new_ids) - set(current_ids))
            passed = bool(structured.get("ok"))
            improved = bool(closed) and not introduced
            patch = _make_patch(candidate, attempt, changed)
            patch_dir = history_path.parent / task_id
            patch_dir.mkdir(parents=True, exist_ok=True)
            patch_file = patch_dir / f"v{int(meta.get('version') or 0) + 1}.patch"
            patch_file.write_text(patch, encoding="utf-8")
            budget["elapsed_ms"] = int(budget.get("elapsed_ms") or 0) + int((time.monotonic() - started) * 1000)
            failure_summary = execution_loop.unittest_failure_summary(structured) or (
                output.strip().splitlines()[-1] if output.strip() else "")
            verification = {"unit_test_exit_code": code, "passed": passed,
                            "log_path": str(log_path), "closed": closed,
                            "introduced": introduced}
            if passed:
                if _input_binding(spec, build) != meta.get("input_binding"):
                    detail = "BINDING_STALE: 输入绑定已变化，拒绝提交候选"
                    _append_repair_history(history_path, {
                        "version": meta.get("version"), "status": "rejected", "action": action,
                        "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                        "failure_identities_before": current_ids, "failure_identities_after": new_ids,
                        "diagnosis": diagnosis, "verification": verification,
                        "patch_path": str(patch_file), "reason": detail, "created_at": _now_utc()})
                    _write_json(meta_path, meta)
                    _repair_state(task, meta, diagnosis, action, "rejected", new_ids, detail)
                    return {"status": "rejected", "changed": False, "detail": detail,
                            "diagnosis": diagnosis, "failure_summary": detail}
                if execution_contract.workspace_files(out_dir) != meta.get("official_baseline"):
                    detail = "BINDING_STALE: 正式工程在返修期间发生变化，拒绝提交"
                    _append_repair_history(history_path, {
                        "version": meta.get("version"), "status": "rejected", "action": action,
                        "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                        "failure_identities_before": current_ids, "failure_identities_after": new_ids,
                        "diagnosis": diagnosis, "verification": verification,
                        "patch_path": str(patch_file), "reason": detail, "created_at": _now_utc()})
                    _write_json(meta_path, meta)
                    _repair_state(task, meta, diagnosis, action, "rejected", new_ids, detail)
                    return {"status": "rejected", "changed": False, "detail": detail,
                            "diagnosis": diagnosis, "failure_summary": detail}
                try:
                    _commit_official(out_dir, attempt, changed, meta["official_baseline"])
                except ValueError as exc:
                    detail = f"BINDING_STALE: {exc}"
                    _append_repair_history(history_path, {
                        "version": meta.get("version"), "status": "rejected", "action": action,
                        "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                        "failure_identities_before": current_ids, "failure_identities_after": new_ids,
                        "diagnosis": diagnosis, "verification": verification,
                        "patch_path": str(patch_file), "reason": detail, "created_at": _now_utc()})
                    _write_json(meta_path, meta)
                    _repair_state(task, meta, diagnosis, action, "rejected", new_ids, detail)
                    return {"status": "rejected", "changed": False, "detail": detail,
                            "diagnosis": diagnosis, "failure_summary": detail}
                if test_target in changed and original_test_bytes is not None:
                    reason = "测试错误受控修订：" + "；".join(diagnosis["reasons"])
                    _save_test_revision(out_dir, task, module, original_test_bytes,
                                        (attempt / test_target).read_bytes(), diagnosis, reason,
                                        status="committed",
                                        review_result="结构守卫通过且全量单测通过，已提交正式工程")
                for rel in changed:
                    target = candidate / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes((attempt / rel).read_bytes())
                meta["version"] = int(meta.get("version") or 0) + 1
                meta["candidate_hash"] = _workspace_digest(candidate)
                meta["official_baseline"] = execution_contract.workspace_files(out_dir)
                meta["failure_identities"] = []
                meta["last_output_tail"] = output[-4000:]
                meta["status"] = "passed"
                _write_json(meta_path, meta)
                _append_repair_history(history_path, {
                    "version": meta["version"], "status": "passed", "action": action,
                    "parent_candidate_hash": candidate_hash,
                    "candidate_after_hash": meta["candidate_hash"],
                    "failure_identities_before": current_ids, "failure_identities_after": [],
                    "closed": closed, "introduced": [], "diagnosis": diagnosis,
                    "verification": verification, "patch_path": str(patch_file),
                    "patch": patch[:20000], "created_at": _now_utc()})
                primary = source_target if source_target in changed else test_target
                content = (Path(out_dir) / primary).read_bytes()
                _repair_state(task, meta, diagnosis, action, "passed", [], "单测通过并提交")
                return {
                    "status": "passed", "changed": True, "committed": True,
                    "path": primary, "content_hash": hashlib.sha256(content).hexdigest(),
                    "lines": len(content.splitlines()), "changed_paths": changed,
                    "notes": execution_loop.unittest_failure_summary(structured) or "单测通过",
                    "detail": "单测通过并提交返修候选", "diagnosis": diagnosis,
                    "candidate_version": meta["version"],
                    "round": task.get("repair_round") or 1,
                }
            if improved:
                if test_target in changed and original_test_bytes is not None:
                    reason = "测试错误受控修订：" + "；".join(diagnosis["reasons"])
                    _save_test_revision(out_dir, task, module, original_test_bytes,
                                        (attempt / test_target).read_bytes(), diagnosis, reason,
                                        status="candidate",
                                        review_result="候选尚有剩余失败，未提交正式工程")
                for rel in changed:
                    target = candidate / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes((attempt / rel).read_bytes())
                meta["version"] = int(meta.get("version") or 0) + 1
                meta["candidate_hash"] = _workspace_digest(candidate)
                meta["failure_identities"] = new_ids
                meta["last_output_tail"] = output[-4000:]
                meta["status"] = "active"
                _write_json(meta_path, meta)
                _append_repair_history(history_path, {
                    "version": meta["version"], "status": "candidate_improved",
                    "action": action, "parent_candidate_hash": candidate_hash,
                    "candidate_after_hash": meta["candidate_hash"],
                    "failure_identities_before": current_ids,
                    "failure_identities_after": new_ids,
                    "closed": closed, "introduced": [], "diagnosis": diagnosis,
                    "verification": verification, "patch_path": str(patch_file),
                    "patch": patch[:20000], "created_at": _now_utc()})
                remaining = ["FAIL @ " + item for item in new_ids]
                _repair_state(task, meta, after_diag, action, "running", remaining, failure_summary)
                return {"status": "failed", "changed": False,
                        "candidate_updated": True, "improved": True,
                        "detail": failure_summary or "候选仍有剩余失败",
                        "failure_summary": failure_summary,
                        "diagnosis": after_diag, "remaining_failures": remaining,
                        "candidate_version": meta["version"]}
            detail = failure_summary or "候选返修未通过"
            if introduced and not closed:
                detail = "引入回归，已回退上一工作版本：" + detail
            _write_json(meta_path, meta)
            _append_repair_history(history_path, {
                "version": meta.get("version"), "status": "reverted", "action": action,
                "parent_candidate_hash": candidate_hash, "candidate_after_hash": candidate_hash,
                "failure_identities_before": current_ids, "failure_identities_after": new_ids,
                "closed": closed, "introduced": introduced, "diagnosis": after_diag,
                "verification": verification, "patch_path": str(patch_file),
                "patch": patch[:20000], "reason": detail, "created_at": _now_utc()})
            _repair_state(task, meta, after_diag, action, "reverted", new_ids, detail)
            return {"status": "failed", "changed": False,
                    "candidate_updated": False, "improved": False,
                    "detail": detail, "failure_summary": detail,
                    "diagnosis": after_diag, "failure_fingerprint": meta.get("candidate_hash"),
                    "round": task.get("repair_round") or 1}
    finally:
        _write_json(meta_path, meta)


def _declared_routes(spec):
    routes = {}

    def collect(value):
        if isinstance(value, dict):
            path = value.get('path') or value.get('endpoint') or value.get('route')
            if isinstance(path, str) and path.startswith('/'):
                method = str(value.get('method') or 'GET').upper()
                routes[method, path] = value.get('payload')
            for key, child in value.items():
                if key not in ('path', 'endpoint', 'route', 'payload') or not path:
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, str):
            for method, path in re.findall(r'(?i)(?:(GET|POST|PUT|PATCH|DELETE|HEAD)\s+)?(/api/[\w./?=&%-]+)', value, re.ASCII):
                routes.setdefault(((method or 'GET').upper(), path), None)

    for key in ('web', 'endpoints', 'api_endpoints', 'routes', 'interfaces', 'delivery_contract'):
        collect(spec.get(key))
    for module in spec.get('modules', []):
        for key in ('interfaces', 'endpoints', 'routes', 'api_endpoints'):
            collect(module.get(key))
    for row in spec.get('acceptance', []):
        collect(row.get('input'))
        collect(row.get('when'))
    return routes


def probe_upgrade(root, spec, build, timeout):
    from manifest_probe import _copy_sandbox

    scaffold = build['scaffold']
    entry = scaffold['assembly']['entry_file']
    health = (build['profile'].get('web') or {}).get('health_path') or '/api/health'
    old = build.get('upgrade_from')
    if old is None:
        return _probe(root, entry, timeout, health)
    existing = {row['id']: row for row in old.get('modules', [])}
    required = {row['id'] for row in spec['modules'] if row['id'] not in existing
                or row.get('interfaces') != existing[row['id']].get('interfaces')}
    imports, targets = {}, {}
    for module in scaffold['modules']:
        identifier = testgen.spec_module_id(module['module_id'])
        path = file_scope.resolve_inside(root, module['file_path'])
        if path.suffix == '.py' and path.is_file():
            tokens = scaffold_check._module_tokens(module)
            tokens.add('.'.join(Path(module['file_path']).with_suffix('').parts))
            dependencies = scaffold_check._imported_names(path, imports_only=True)
            for token in tokens:
                imports[token] = dependencies
            targets[identifier] = tokens
        elif path.is_file() and path.suffix in ('.html', '.js', '.css'):
            required.discard(identifier)
    entry_path = file_scope.resolve_inside(root, entry)
    reachable = scaffold_check._reachable_imports(entry_path, imports)
    reachable.add(entry_path.stem)
    missing = sorted(key for key in required if not reachable.intersection(targets.get(key, set())))
    if missing:
        raise AgenticExecutionError('WEB_WIRING_FAILED', f'入口未引用新增模块：{missing}')
    previous = _declared_routes(old)
    endpoints = {key: payload for key, payload in _declared_routes(spec).items() if key not in previous}
    # Windows 子进程刚终止时目录句柄释放可能滞后，清理失败不能把通过的探测判成错误。
    with tempfile.TemporaryDirectory(prefix='ideaflow-upgrade-',
                                     ignore_cleanup_errors=True) as folder:
        sandbox = _copy_sandbox(root, Path(folder))
        return _probe(sandbox, entry, timeout, health, endpoints=endpoints)


def _probe_get(host, port, path, deadline):
    client = HTTPConnection(host, port, timeout=min(2, max(.01, deadline - time.monotonic())))
    try:
        client.request("GET", path)
        response = client.getresponse()
        location = response.getheader("Location") or ""
        response.read(4096)
        return response.status, location
    finally:
        client.close()


def _probe_entry(host, port, deadline, *, max_redirects=5):
    path = "/"
    visited = set()
    trail = []
    for _ in range(max_redirects + 1):
        if path in visited:
            raise AgenticExecutionError("WEB_REDIRECT_LOOP", f"重定向循环：{path}")
        visited.add(path)
        status, location = _probe_get(host, port, path, deadline)
        trail.append((path, status))
        if not 300 <= status < 400:
            return status, path, trail
        if not location:
            raise AgenticExecutionError("WEB_REDIRECT_INVALID", f"{path} 返回 {status} 但缺少 Location")
        parsed = urlsplit(location)
        if parsed.scheme and parsed.scheme != "http":
            raise AgenticExecutionError("WEB_REDIRECT_EXTERNAL", f"重定向目标不允许：{location}")
        if parsed.netloc:
            origin_port = parsed.port or 80
            if parsed.hostname != host or origin_port != port:
                raise AgenticExecutionError("WEB_REDIRECT_EXTERNAL", f"重定向目标越出允许来源：{location}")
        target = parsed.path or "/"
        if not target.startswith("/"):
            raise AgenticExecutionError("WEB_REDIRECT_INVALID", f"重定向目标非法：{location}")
        if parsed.query:
            target += "?" + parsed.query
        path = target
    raise AgenticExecutionError("WEB_REDIRECT_LOOP", f"重定向超过 {max_redirects} 次：{trail}")


def _probe(root, entry, timeout, health="/api/health", *, endpoints=None):
    host = "127.0.0.1"
    with socket.socket() as sock:
        sock.bind((host, 0))
        port = sock.getsockname()[1]
    argv = [sys.executable, "-B", entry, "--host", host, "--port", str(port)]
    deadline = time.monotonic() + timeout
    responses = {}
    result = None
    with _process(argv, root) as proc:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AgenticExecutionError("WEB_EXITED", f"{entry} exit={proc.returncode}")
            try:
                health_status, _ = _probe_get(host, port, health, deadline)
                responses[health] = health_status
                if health_status != 200:
                    break
                final_status, final_path, trail = _probe_entry(host, port, deadline)
                for path, status in trail:
                    responses[path] = status
                if final_path != "/" and final_path not in responses:
                    responses[final_path] = final_status
                if final_status != 200:
                    break
                for (method, path), payload in (endpoints or {}).items():
                    client = HTTPConnection(host, port, timeout=min(3, max(.01, deadline - time.monotonic())))
                    try:
                        body = json.dumps(payload) if payload is not None else None
                        client.request(method, path, body, {'Content-Type': 'application/json'})
                        status = client.getresponse().status
                        responses[path if method == 'GET' else f'{method} {path}'] = status
                        if not 200 <= status < 300:
                            raise AgenticExecutionError('WEB_WIRING_FAILED', f'{method} {path}: HTTP {status}')
                    finally:
                        client.close()
                result = {"kind": "http", "status": "passed", "port": port,
                          "responses": responses, "entry": final_path}
                break
            except (OSError, HTTPException):
                time.sleep(.1)
    if result is None:
        raise AgenticExecutionError("WEB_HEALTH_FAILED", str(responses or "启动超时"))
    deadline_close = time.monotonic() + 2
    while time.monotonic() < deadline_close:
        with socket.socket() as probe:
            probe.settimeout(.05)
            if probe.connect_ex((host, port)) != 0:
                break
        time.sleep(.02)
    return result


def _entry_ok(root, entry):
    path = file_scope.resolve_inside(root, entry)
    if not path.is_file() or not path.read_bytes().strip():
        return False
    if path.suffix.lower() == ".html":
        try:
            source = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            return False
        return bool(re.search(r"<(?:!doctype\s+html|html|body)\b", source, re.I))
    if path.suffix == ".py":
        try:
            compile(path.read_bytes(), entry, "exec")
        except (SyntaxError, ValueError):
            return False
    return True


def _unit_refs(root, module):
    name = module.get("test_file")
    if not name or module.get("language", "python") != "python":
        return
    path = file_scope.resolve_inside(root, name)
    if not path.is_file():
        return
    parts = path.relative_to(root).with_suffix("").parts
    if parts[0] != "tests" or not all(part.isidentifier() for part in parts):
        raise AgenticExecutionError("INVALID_TEST_PATH", name)
    try:
        tree = ast.parse(path.read_bytes(), filename=name)
    except SyntaxError as exc:
        raise AgenticExecutionError("INVALID_TEST_SOURCE", str(exc)) from exc
    bases = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            bases.update((a.asname or a.name) + ".TestCase" for a in node.names if a.name == "unittest")
        elif isinstance(node, ast.ImportFrom) and node.module == "unittest":
            bases.update(a.asname or a.name for a in node.names if a.name == "TestCase")
        elif isinstance(node, ast.ClassDef) and any(ast.unparse(b) in bases for b in node.bases):
            bases.add(node.name)
            for method in node.body:
                if isinstance(method, ast.FunctionDef) and method.name.startswith("test_"):
                    yield ".".join((*parts, node.name, method.name)), method


def _module_acceptance(module, rows):
    mid = testgen.spec_module_id(module["module_id"])
    for row in rows:
        if row.get("module_ids"):
            matches = mid in {testgen.spec_module_id(m) for m in row["module_ids"]}
        elif module.get("acceptance_ids"):
            matches = row["id"] in module["acceptance_ids"]
        else:
            requirements = row.get("requirement_ids") or [row.get("requirement_id")]
            matches = bool(set(requirements).intersection(module.get("requirement_ids", [])))
        if matches:
            yield row["id"]


_NL_SENTENCE_RE = re.compile(r"[，。；！？、,.;!?→]")


def _is_literal_ui_expectation(text: str) -> bool:
    """Only treat short, non-sentence text as a literal innerText assertion."""
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 24:
        return False
    return _NL_SENTENCE_RE.search(cleaned) is None


def _static_steps(row):
    """Compile observable instructions from the frozen ACC, never from generated HTML."""
    steps = []
    action = str(row.get("action") or row.get("input") or "")
    selector = r"#[a-zA-Z_][\w-]*"
    for op, value in re.findall(rf"(click|点击|press|按下)\s*({selector}|[A-Za-z0-9]+)", action, re.I):
        if op.lower() in {"press", "按下"}:
            steps.append({"action": "press", "key": value})
        elif value.startswith("#"):
            steps.append({"action": "click", "selector": value})
    has_explicit_action = bool(steps)
    expected = str(row.get("expected") or row.get("criterion") or "").strip()
    match = re.fullmatch(rf"({selector})\s*(?:=|显示|为)\s*(.+)", expected)
    is_generic = False
    if match:
        steps.append({"action": "expect_text", "selector": match[1], "text": match[2]})
    elif re.fullmatch(selector, expected):
        steps.append({"action": "expect_selector", "selector": expected})
    elif expected:
        text = re.sub(r"^(?:页面)?(?:文本)?(?:出现|显示|包含)\s*", "", expected).strip()
        if _is_literal_ui_expectation(text):
            steps.append({"action": "expect_text", "text": text})
        else:
            # Natural-language behavioral description: assert real visible DOM rendering
            # rather than matching the entire Chinese/English sentence as literal innerText.
            steps.append({"action": "expect_selector",
                          "selector": "body *:not(script):not(style)", "state": "visible"})
            is_generic = not has_explicit_action
    return steps, is_generic


def _static_cases(spec, entry, cases):
    if any(c["executor"] not in {"page", "browser"} for c in cases):
        raise AgenticExecutionError("INVALID_CASE_MAPPING", "Static checks must use page or browser")
    covered = {(acc, c["category"]) for c in cases for acc in c["acceptance_ids"]}
    only_pages = bool(cases) and all(c["executor"] == "page" for c in cases)
    force_browser = only_pages and all(any(acc == row["id"] for acc, _ in covered)
                                       for row in spec["acceptance"])
    generic_groups: dict[tuple[tuple[str, ...], str], list[str]] = {}
    generic_steps: dict[tuple[tuple[str, ...], str], list[dict]] = {}
    for row in spec["acceptance"]:
        acc = row["id"]
        categories = testgen.acceptance_categories(row)
        category = "normal" if "normal" in categories else categories[0]
        if (acc, category) in covered and not force_browser:
            continue
        steps, is_generic = _static_steps(row)
        if not any(s["action"].startswith("expect_") for s in steps):
            raise AgenticExecutionError("INVALID_CASE_MAPPING", f"{acc}: missing observable expectation")
        if not any(c["executor"] == "page" for c in cases):
            cases.append(dict(acc=acc, category=category, executor="page", test_ref=f"web:entry:{entry}",
                              execution={"path": "/" + entry, "method": "GET"},
                              expected={"status": 200, "contains": ["<title", "<script"]}))
        if is_generic:
            mod_key = tuple(sorted(str(m) for m in (row.get("module_ids") or [])))
            group_key = (mod_key, category)
            generic_groups.setdefault(group_key, []).append(acc)
            generic_steps.setdefault(group_key, steps)
            continue
        cases.append(dict(acc=acc, category=category, executor="browser", test_ref=f"web:browser:{acc}",
                          execution={"steps": [{"action": "goto", "path": "/" + entry},
                              {"action": "expect_selector", "selector": "head title:not(:empty)", "state": "attached"},
                              {"action": "expect_selector", "selector": "script[src],script:not(:empty)", "state": "attached"},
                              *steps], "timeout_ms": 3000, "fail_on_console_error": True},
                          expected={"status": "passed"}))
    for group_key, acc_ids in generic_groups.items():
        _, category = group_key
        first_acc = acc_ids[0]
        cases.append(dict(acc=first_acc, acceptance_ids=acc_ids, category=category,
                          executor="browser", test_ref=f"web:browser:{first_acc}",
                          execution={"steps": [{"action": "goto", "path": "/" + entry},
                              {"action": "expect_selector", "selector": "head title:not(:empty)", "state": "attached"},
                              {"action": "expect_selector", "selector": "script[src],script:not(:empty)", "state": "attached"},
                              *generic_steps[group_key]], "timeout_ms": 5000, "fail_on_console_error": True},
                          expected={"status": "passed"}))
    return cases


def _probe_static(root, spec, build, timeout):
    import web_project
    from t_acc_pipeline import static_http_tools
    StaticHTTPAdapter, run_cases = static_http_tools()
    profile = build["profile"]
    modules = build["scaffold"]["modules"]
    assets = {name: dict(file_path=name, language=scaffold_contract.ASSET_SUFFIXES[Path(name).suffix.lower()])
              for module in modules for name in _asset_paths(module)}
    web_project._assemble_static_assets(root, profile, {"modules": list(assets.values())},
                                        contract=profile["delivery_contract"])
    cases = build_agentic_case_mapping(root, spec, build["scaffold"], profile, write=False)["cases"]
    checks = [c for c in cases if c["executor"] in {"page", "browser"}]
    if not checks:
        raise AgenticExecutionError("INVALID_CASE_MAPPING", "missing static checks")
    adapter = StaticHTTPAdapter()
    session = adapter.start(root, contract={"entry": profile["entry_file"]})
    try:
        health = adapter.health_check(session)
        if health["status"] != "passed":
            raise AgenticExecutionError("INVALID_ENTRY", str(health))
        results = run_cases(checks, root, deadline=time.monotonic() + timeout,
                            web={"adapter": adapter, "session": session})
        failed = [r for r in results if r["status"] != "passed"]
        if failed:
            raise AgenticExecutionError("STATIC_CHECK_FAILED", str(failed[0])[:2000])
        return dict(kind="static_web", status="passed", url=session.url, http_status=health["status_code"],
                    cases=[r["case_id"] for r in results])
    finally:
        adapter.stop(session)


def _external_cases(spec, profile):
    if profile["capability"] == "cli":
        from workbench_tacc import canonical_cli_external_cases
        return profile.get("external_cases") or canonical_cli_external_cases(spec, profile["entry_file"])
    web = profile.get("web") or {}
    cases = testgen.web_check_external_cases(spec, profile)
    if profile["capability"] == "static_web" and profile["entry_file"].lower().endswith(".html"):
        return _static_cases(spec, profile["entry_file"], cases)
    if profile["capability"] == "web_service":
        health = web["health_path"]
        rows = [r for r in spec["acceptance"] if "normal" in testgen.acceptance_categories(r)]
        owner = next((r for r in rows if any(health in str(r.get(k, ""))
                      for k in ("input", "criterion", "verify"))), None)
        if owner is None:
            refs = (profile.get("delivery_contract", {}).get("references") or {}).get("requirements")
            linked = [r for r in rows if r.get("requirement_id") in (refs or [])]
            if len(linked) == 1:
                owner = linked[0]
            else:
                pool = linked or rows
                startup_hints = ("首页", "启动", "服务", "页面", "打开", "健康", "health", "http://", "127.0.0.1", "localhost")
                owner = next(
                    (r for r in pool if any(
                        h in str(r.get(k, "")).lower()
                        for k in ("input", "criterion", "expected", "verify")
                        for h in startup_hints
                    )),
                    pool[0] if pool else None,
                )
        for kind, path in (("http", health), ("page", "/")):
            if any(c["executor"] == kind and c["execution"].get("path") == path for c in cases):
                continue
            if owner is None:
                raise AgenticExecutionError("INVALID_CASE_MAPPING", f"缺少 {path} 的冻结验收映射")
            expected = {"status": 200}
            if kind == "page":
                expected["contains"] = ["<html"]
            cases.append({"acc": owner["id"], "category": "normal", "executor": kind,
                          "test_ref": f"web:{kind}:{path}", "execution": {"path": path, "method": "GET"},
                          "expected": expected})
    return cases


def _terms(value):
    text = str(value).lower()
    words = {w.removesuffix("s") for w in re.findall(r"[a-z]{3,}", text)}
    words.update(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))
    # Bridge natural-language requirements and identifiers in Python / HTTP paths.
    for group in ("窗口 window", "冲突 conflict", "满员 容量 capacity seat full", "历史 history",
                  "只读 readonly", "名单 roster", "统计 statistic stat", "分数 score",
                  "录分 grade grading 成绩", "学分 credit", "最近 latest", "课表 timetable",
                  "退课 drop", "角色 role", "重置 reset", "权限 permission 越权",
                  "课程 course", "拦截 blocked rejection", "关闭 closed", "切换 switch",
                  "教师 teacher", "选课 enrollment enroll"):
        aliases = set(group.split())
        if words & aliases:
            words.difference_update(aliases)
            words.add(group.split()[0])
    words.difference_update({"the", "and", "for", "none", "api", "test", "get", "post",
                             "error", "invalid", "missing", "failed"})
    return words


def _scenario_signals(name, body):
    tokens = set(name.split("_"))
    errors = {"denied", "denials", "invalid", "conflict", "conflicts", "reject", "rejected", "rejection",
              "rejections", "forbidden", "closed", "missing", "fail", "failed", "unauthorized"}
    bounds = {"limit", "limits", "empty", "zero", "full", "readonly", "lower"}
    signals = {}
    body_tokens = set(re.findall("[a-z]+", body.lower()))
    if tokens & errors:
        signals["error"] = 14
    elif body_tokens & (errors | {"error"}) or re.search(r"assertRaises|\b(?:400|401|403|404|409|422)\b", body):
        signals["error"] = 9
    if tokens & bounds or "last_seat" in name:
        signals["boundary"] = 15
    elif body_tokens & bounds or re.search(r"(?<![\w.\[])(?:100|101|0)(?![\w.])|last_seat", body):
        signals["boundary"] = 9
    if not signals or (not tokens & (errors | bounds) and "last_seat" not in name
                       and re.search(r"assert(?:Equal|True|False|In|CountEqual)|\b20[01]\b", body)):
        signals["normal"] = 8
    elif tokens & {"allows", "succeeds", "accepts", "success"} and "assertEqual" in body:
        signals["normal"] = 8
    return signals


def _assign_methods(candidates):
    # Prefer strong matches. Reassign only along a path with a free method.
    owners, matches = {}, {}
    for choices in candidates.values():
        choices.sort(key=lambda item: -item[0])

    def assign(pair, seen):
        for _, ref, mid in candidates[pair]:
            if ref in seen:
                continue
            seen.add(ref)
            if ref not in owners or assign(owners[ref], seen):
                owners[ref] = pair
                matches[pair] = (ref, mid)
                return True
        return False

    for pair in sorted(candidates, key=lambda p: -candidates[p][0][0]):
        for _, ref, mid in candidates[pair]:
            if ref not in owners:
                owners[ref] = pair
                matches[pair] = (ref, mid)
                break
    for pair in candidates:
        if pair not in matches:
            assign(pair, set())
    return matches


def _load_parent_protected_files(root: Path, spec: dict, *, include_current: bool = False) -> list[str]:
    """Return frozen baseline protected_files (excluding t_acc_cases.json) during spec upgrades or post-freeze reopens."""
    spec_ver = int(spec.get("version") or 1)
    if spec_ver <= 1 and not include_current:
        return []
    try:
        import t_acc_pipeline
        base_dir = t_acc_pipeline.control_root(root) / "baseline"
    except Exception:
        return []
    if not base_dir.is_dir():
        return []
    best_ver = 0
    best_files: list[str] = []
    for bfile in sorted(base_dir.rglob("baseline-v*.json")):
        try:
            meta = json.loads(bfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ver = int(meta.get("version") or 0)
        if ver <= 0 or (ver > spec_ver if include_current else ver >= spec_ver) or ver < best_ver:
            continue
        rows = meta.get("protected_files") or []
        files = [
            str(r.get("path") or "").replace("\\", "/")
            for r in rows
            if isinstance(r, dict) and r.get("path")
            and str(r.get("path") or "").replace("\\", "/") != "tests/t_acc_cases.json"
        ]
        if files:
            best_ver = ver
            best_files = files
    return best_files


def _load_parent_baseline_cases(root: Path, spec: dict) -> list[dict]:
    """Load frozen parent baseline cases when upgrading spec version > 1 so existing case IDs/order stay immutable."""
    spec_ver = int(spec.get("version") or 1)
    if spec_ver <= 1:
        return []
    try:
        import t_acc_pipeline
        base_dir = t_acc_pipeline.control_root(root) / "baseline"
    except Exception:
        return []
    if not base_dir.is_dir():
        return []
    best_ver = 0
    best_cases: list[dict] = []
    for bfile in sorted(base_dir.rglob("baseline-v*.json")):
        try:
            meta = json.loads(bfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ver = int(meta.get("version") or 0)
        if ver <= 0 or ver >= spec_ver or ver < best_ver:
            continue
        cfile = bfile.with_name(f"cases-v{ver}.json")
        if not cfile.is_file():
            continue
        try:
            cdoc = json.loads(cfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(cdoc, dict) and isinstance(cdoc.get("cases"), list) and cdoc["cases"]:
            best_ver = ver
            best_cases = cdoc["cases"]
    return best_cases


def _preserve_parent_cases(parent_cases: list[dict], incoming: list[dict]) -> list[dict]:
    """Preserve frozen parent cases verbatim in exact order and append only new cases with fresh sequential IDs."""
    if not parent_cases:
        return incoming

    def sig(case: dict) -> tuple:
        return (
            tuple(case.get("acceptance_ids") or ()),
            str(case.get("category") or ""),
            str(case.get("level") or ""),
            str(case.get("test_ref") or ""),
            str(case.get("executor") or ""),
            json.dumps(case.get("execution") or {}, sort_keys=True, ensure_ascii=False),
        )

    merged: list[dict] = [dict(c) for c in parent_cases]
    seen_sigs = {sig(c) for c in merged}
    seen_ids = {str(c.get("case_id") or "") for c in merged}
    for entry in incoming:
        if sig(entry) in seen_sigs:
            continue
        ids = entry.get("acceptance_ids") or ["ACC"]
        cat = str(entry.get("category") or "normal").upper()
        seq = len(merged) + 1
        cid = f"CASE-{ids[0]}-{cat}-{seq:03d}"
        while cid in seen_ids:
            seq += 1
            cid = f"CASE-{ids[0]}-{cat}-{seq:03d}"
        new_entry = dict(entry, case_id=cid)
        merged.append(new_entry)
        seen_sigs.add(sig(new_entry))
        seen_ids.add(cid)
    return merged


def build_agentic_case_mapping(out_dir: Path, spec: dict, scaffold: dict, profile: dict,
                               *, write: bool = True) -> dict:
    root = out_dir.resolve()
    rows = spec["acceptance"]
    categories = {r["id"]: testgen.acceptance_categories(r) for r in rows}
    source_hash = hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    entries = []

    def add(ids, category, ref, level, **fields):
        if not ids or any(category not in categories.get(i, ()) for i in ids):
            raise AgenticExecutionError("INVALID_CASE_MAPPING", ref)
        source = f"spec.json#{ids[0]}"
        entries.append({"case_id": f"CASE-{ids[0]}-{category.upper()}-{len(entries)+1:03d}",
                        "acceptance_ids": ids, "category": category, "level": level,
                        "framework": "unittest", "test_ref": ref, "source_ref": source,
                        "source_hash": source_hash, "oracle_ref": source, "timeout_seconds": 30,
                        **fields})

    originals = {m["id"]: m for m in spec.get("modules", [])}
    all_acc_ids = [r["id"] for r in rows]
    candidates = {}
    extra_category_refs: list[tuple[str, str]] = []
    topics = {r["id"]: _terms([r.get(k) for k in ("criterion", "input", "expected", "errors")])
              for r in rows}
    numbers = {r["id"]: set(re.findall(r"(?<![A-Za-z0-9])\d+(?!\d)",
                                      f"{r.get('input')} {r.get('expected')}")) for r in rows}
    for module in scaffold["modules"]:
        eligible = list(_module_acceptance(module, rows))
        original = originals.get(testgen.spec_module_id(module["module_id"]), {})
        declared = set(original.get("acceptance_ids") or [])
        for item in original.get("acceptance_items") or []:
            declared.update(re.findall(r"\bACC-[A-Za-z0-9_-]+", str(item)))
        primary = declared.intersection(eligible)
        # Legacy specs infer broad ownership from requirements. Explicit row links win.
        linked = {r["id"] for r in rows if r.get("module_ids") and r["id"] in eligible}
        defaults = [i for i in eligible if i in primary or i in linked] if len(primary) == 1 else eligible
        for ref, node in _unit_refs(root, module):
            method = node.name.lower()
            tokens = method.split("_")
            category = next((t for t in tokens if t in {"normal", "boundary", "error"}), None)
            tagged = [i for i in eligible if "_" + i.lower().replace("-", "_") + "_" in method + "_"]
            if "acc" in tokens and not tagged:
                tagged = [i for i in all_acc_ids if "_" + i.lower().replace("-", "_") + "_" in method + "_"]
            if len(tagged) > 1:
                raise AgenticExecutionError("INVALID_CASE_MAPPING", ref)
            if "acc" in tokens and not tagged:
                if not module.get("acceptance_ids"):
                    continue
                raise AgenticExecutionError("INVALID_CASE_MAPPING", ref)
            targets = tagged or defaults
            if category and len(targets) == 1 and category not in categories[targets[0]]:
                extra_category_refs.append((targets[0], ref))
                continue
            body = ast.unparse(ast.Module(body=node.body, type_ignores=[]))
            title, content = _terms(method), _terms(body)
            signals = {category: 100} if category else _scenario_signals(method, body)
            literals = {str(n.value) for n in ast.walk(node)
                        if isinstance(n, ast.Constant) and type(n.value) is int}
            for acc in targets:
                overlap = 5 * len(title & topics[acc]) + len(content & topics[acc])
                if not overlap and len(targets) > 1:
                    continue
                ownership = 1000 if tagged else 20 if len(targets) == 1 else 10 if acc in declared else 0
                shared = numbers[acc] & literals
                for kind in categories[acc]:
                    if kind in signals:
                        score = ownership + overlap + signals[kind]
                        if kind == "error" and any(len(n) == 3 and n.startswith("4") for n in shared):
                            score += 10
                        if kind == "normal" and any(n != "0" and not 400 <= int(n) < 600 for n in shared):
                            score += 10
                        if kind == "error" and "PermissionError" in body and "403" in numbers[acc]:
                            score += 12
                        candidates.setdefault((acc, kind), []).append((score, ref, module["module_id"]))
    for acc_id, ref in extra_category_refs:
        if not all((acc_id, kind) in candidates for kind in categories.get(acc_id, ())):
            raise AgenticExecutionError("INVALID_CASE_MAPPING", ref)
    for (acc, kind), (ref, mid) in _assign_methods(candidates).items():
        add([acc], kind, ref, "unit", module_ids=[mid],
            executor="cli", execution={}, expected={"exit_code": 0})
    for raw in _external_cases(spec, profile):
        ids = raw.get("acceptance_ids") or [raw["acc"]]
        links = {}
        if profile["capability"] == "static_web":
            links["module_ids"] = [m["module_id"] for m in logical_modules(scaffold)
                                   if set(ids).intersection(m.get("acceptance_ids", []))]
        add(ids, raw["category"], raw["test_ref"], "external", **links,
            executor=raw.get("executor", "cli"), execution=raw["execution"], expected=raw["expected"],
            **{k: raw[k] for k in ("source_ref", "oracle_ref", "timeout_seconds") if k in raw})
    if profile.get("capability") == "web_service":
        non_py_ids = {
            m["module_id"] for m in scaffold["modules"]
            if m.get("language", "python") != "python" and not m.get("test_file")
        }
        if non_py_ids:
            acc_owners: dict[str, set[str]] = {}
            for m in scaffold["modules"]:
                for acc_id in _module_acceptance(m, rows):
                    acc_owners.setdefault(acc_id, set()).add(m["module_id"])
            covered_pairs = {
                (acc_id, str(e.get("category") or ""))
                for e in entries for acc_id in (e.get("acceptance_ids") or [])
            }
            grouped: dict[tuple[tuple[str, ...], str], list[str]] = {}
            for row in rows:
                acc_id = row["id"]
                owners = acc_owners.get(acc_id, set())
                if not owners or not owners.issubset(non_py_ids):
                    continue
                for kind in categories.get(acc_id, ()):
                    if (acc_id, kind) in covered_pairs:
                        continue
                    grouped.setdefault((tuple(sorted(owners)), kind), []).append(acc_id)
            for (owners_tuple, kind), acc_ids in grouped.items():
                add(acc_ids, kind, f"web:page:/:{kind}", "external",
                    module_ids=list(owners_tuple),
                    executor="page",
                    execution={"path": "/", "method": "GET"},
                    expected={"status": 200, "contains": ["<html", "<script"]})
    parent_cases = _load_parent_baseline_cases(root, spec)
    if parent_cases:
        entries = _preserve_parent_cases(parent_cases, entries)
    doc = testgen.build_case_mapping_document(entries)
    if not entries:
        raise AgenticExecutionError("NO_TESTS", "未发现可追溯的验收用例")
    scaffold_contract.require_valid(doc, "test-case.schema.json", "验收用例")
    if write:
        scaffold_contract.write_json(file_scope.resolve_inside(root, "tests/t_acc_cases.json"), doc)
    return doc


def assemble_agentic(out_dir: Path, spec: dict, build: dict, runner=None, *, timeout: int = 300) -> dict:
    with _workspace_lock(out_dir):
        return _assemble(out_dir, spec, build, runner, timeout)


def _is_concrete_artifact_path(raw: object) -> bool:
    """Distinguish real file paths from natural-language labels in required_artifacts."""
    if not isinstance(raw, str):
        return False
    text = raw.strip().replace("\\", "/")
    if not text or any(ch.isspace() for ch in text) or text.endswith("/"):
        return False
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text) or ".." in text.split("/"):
        return True  # Let file_scope.resolve_inside reject unsafe paths explicitly.
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", text):
        return False
    name = text.rsplit("/", 1)[-1]
    return "." in name or "/" in text


def _assemble(out_dir, spec, build, runner, timeout):
    root = out_dir.resolve()
    entry = build["scaffold"]["assembly"]["entry_file"]
    web = build["profile"]["capability"] == "web_service"
    health = (build["profile"].get("web") or {}).get("health_path")
    required = [
        name.strip().replace("\\", "/")
        for name in (build["profile"].get("delivery_contract", {}).get("required_artifacts") or [])
        if _is_concrete_artifact_path(name)
    ]
    module_files = {path for m in build["scaffold"]["modules"]
                    for path in _asset_paths(m)}
    missing = [name for name in required if name != entry and not file_scope.resolve_inside(root, name).is_file()
               and name not in module_files]
    valid = _entry_ok(root, entry)
    probed = False
    upgrade_wiring_needed = False
    upgrade_wiring_detail = ""
    if valid and web and not missing:
        try:
            with protect_files(root, tests=True):
                probe_upgrade(root, spec, build, min(timeout, 15))
            probed = True
        except AgenticExecutionError as exc:
            if exc.code not in {"WEB_HEALTH_FAILED", "WEB_EXITED", "WEB_WIRING_FAILED",
                                "WEB_REDIRECT_LOOP", "WEB_REDIRECT_INVALID",
                                "WEB_REDIRECT_EXTERNAL"}:
                raise
            if build.get("upgrade_from") is not None and exc.code == "WEB_WIRING_FAILED":
                # 规格升版后新增模块尚未接入既有入口与前端页面：交由 ASSEMBLE 阶段完成接线，随后仍由下方 probe_upgrade 严格复验。
                upgrade_wiring_needed = True
                upgrade_wiring_detail = str(exc)
            else:
                # 探测失败来自装配检查/既有代码，不自动调用模型改写业务入口。
                raise AgenticExecutionError(
                    "WEB_PROBE_FAILED", f"{exc.code}: {exc}") from exc
    if not valid or missing or upgrade_wiring_needed:
        if upgrade_wiring_needed:
            web_dir = root / "web"
            web_assets = sorted(
                p.relative_to(root).as_posix()
                for p in (web_dir.rglob("*") if web_dir.is_dir() else [])
                if p.is_file() and p.suffix.lower() in {".html", ".htm", ".js", ".css"}
            )
            wiring_paths = list(dict.fromkeys([entry, *web_assets, *missing]))
            name = (
                f"规格升版接线：将新增模块接入入口 {entry} 及前端页面（{upgrade_wiring_detail}），"
                f"保留全部既有功能与接口，新增对应的后端路由与前端交互界面（如登录页、管理员账号发放、修改密码等），"
                f"支持 --host 和 --port，启动自测 {health} 和 / 后关闭服务"
            )
            execute_code_task(root, spec, build, {"task_id": "ASSEMBLE", "name": name,
                                                 "write_paths": wiring_paths},
                              runner=runner, timeout=max(timeout, _default_timeout()))
        else:
            name = "整合已有模块，按冻结交付契约实现入口"
            if web:
                name += f"，接入 web/ 资源，支持 --host 和 --port，启动自测 {health} 和 / 后关闭服务"
            execute_code_task(root, spec, build, {"task_id": "ASSEMBLE", "name": name,
                                                 "write_paths": ([] if valid else [entry]) + missing},
                              runner=runner, timeout=timeout)
    if not _entry_ok(root, entry):
        raise AgenticExecutionError("INVALID_ENTRY", entry)
    path = file_scope.resolve_inside(root, "app_manifest.json")
    scaffold, profile = build["scaffold"], build["profile"]
    manifest = scaffold_contract.build_manifest_draft(
        spec, scaffold, profile=profile, created_at=scaffold["created_at"])
    if web:
        if build.get("web_quality_policy") == "v2":
            from web_quality_probes import check_single_threaded_server_ast
            issues = check_single_threaded_server_ast(root / entry)
            if issues:
                evidence = dict(status="failed", ast=dict(status="failed", issues=issues))
                _write_json(root / "artifacts/agentic_delivery.json",
                            dict(status="failed", web_quality=evidence))
                raise AgenticExecutionError("WEB-SINGLE-THREADED-SERVER", entry)
        if not probed or missing:
            try:
                with protect_files(root, tests=True):
                    probe_upgrade(root, spec, build, min(timeout, 15))
            except AgenticExecutionError as exc:
                if exc.code in {"WEB_HEALTH_FAILED", "WEB_EXITED", "WEB_WIRING_FAILED",
                                "WEB_REDIRECT_LOOP", "WEB_REDIRECT_INVALID",
                                "WEB_REDIRECT_EXTERNAL"}:
                    raise AgenticExecutionError(
                        "WEB_PROBE_FAILED", f"{exc.code}: {exc}") from exc
                raise
        # Schema 的 verified 留给正式验收，装配完成只标记运行时。
        manifest["web_runtime"]["stage"] = "assembled"
        manifest["entrypoint"]["start_command"] = list(profile["web"]["start_command"])
    scaffold_contract.require_valid(manifest, "app-manifest.schema.json", "成品清单")
    scaffold_contract.write_json(path, manifest)
    build["cases"] = build_agentic_case_mapping(root, spec, scaffold, profile)
    lock = file_scope.resolve_inside(root, "requirements.lock")
    if not lock.exists():
        if (profile.get("dependencies") or {}).get("packages"):
            raise AgenticExecutionError("MISSING_LOCK", lock.name)
        lock.touch()
    readme = file_scope.resolve_inside(root, "README.md")
    if not readme.is_file() or not readme.read_bytes().strip():
        files = list(execution_contract.workspace_files(root))
        readme.write_text(assembly.generate_readme(manifest, scaffold, files, profile),
                          encoding="utf8", newline="\n")
    if profile["capability"] == "static_web":
        _probe_static(root, spec, build, timeout)
    refresh_agentic_g1(root)
    build["scaffold_check"] = scaffold_check.check_scaffold(root)
    return manifest


def refresh_agentic_g1(root: Path):
    manifest = json.loads(file_scope.resolve_inside(root, "app_manifest.json").read_bytes())
    pf_path = file_scope.resolve_inside(root, "project_files.json")
    if pf_path.is_file() or (manifest.get("delivery_contract") or {}).get("capability") == "static_web":
        current_files = sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() and p.relative_to(root).as_posix() != "manifest.json"
            and not assembly.excluded(p.relative_to(root))
        )
        assembly.write_json(pf_path, {"files": sorted(set(current_files) | {"project_files.json"})})
    assembly.write_g1_manifest(root, manifest)
    problems = assembly.verify_g1_manifest(root)
    if problems:
        raise AgenticExecutionError("G1_FAILED", str(problems))


def _norm_rel(path: str) -> str:
    return str(path).replace("\\", "/").lstrip("./")


def _is_frozen_feedback_path(rel: str) -> bool:
    norm = _norm_rel(rel)
    return (norm in _FROZEN or norm == "tests/t_acc_cases.json"
            or norm.startswith("tests/"))


def _validate_candidate_paths(baseline: dict[str, str], current: dict[str, str],
                              allowed_set: set[str]) -> list[str]:
    changed = sorted(p for p in baseline.keys() | current.keys()
                     if baseline.get(p) != current.get(p))
    violations = [p for p in changed if _is_frozen_feedback_path(p) or p not in allowed_set]
    if violations:
        raise AgenticExecutionError("PATH_VIOLATION", ", ".join(violations[:20]))
    return changed


def _self_check_candidate_files(candidate_root: Path, changed_files: list[str],
                                build: dict, timeout: int = 60) -> None:
    """按文件类型对候选副本中的变更文件跑对应自检。"""
    py_changed = [p for p in changed_files if p.endswith(".py")]
    for rel in py_changed:
        path = file_scope.resolve_inside(candidate_root, rel)
        try:
            compile(path.read_bytes(), rel, "exec")
        except (SyntaxError, ValueError) as exc:
            raise AgenticExecutionError("SYNTAX_ERROR", f"{rel}: {exc}") from exc
    if py_changed:
        tests = [m["test_file"] for m in (build.get("scaffold") or {}).get("modules") or []
                 if m.get("test_file") and (candidate_root / m["test_file"]).is_file()]
        if tests:
            cmd = [sys.executable, "-B", "-m", "unittest", *tests]
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                       PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(candidate_root))
            proc = run_command(cmd, cwd=candidate_root, env=env, timeout=min(timeout, 60))
            if proc.returncode != 0:
                detail = (_decode(proc.stdout) + "\n" + _decode(proc.stderr))[-2000:]
                raise AgenticExecutionError("UNIT_TEST_FAILED", detail)
    for rel in changed_files:
        if rel.endswith((".js", ".html", ".css")):
            path = file_scope.resolve_inside(candidate_root, rel)
            if not path.is_file() or not path.read_bytes().strip():
                raise AgenticExecutionError("MISSING_OR_EMPTY_TARGET", rel)


def commit_candidate_files(out_dir: Path, candidate_root: Path, allowed_write_paths: list[str], *,
                           baseline_files: dict[str, str] | None = None,
                           journal_dir: Path | None = None,
                           fault_after_index: int | None = None) -> list[str]:
    """将迭代级候选副本中的批准差异一次性带日志原子提交回 workspace，第 N 个失败时逆序回滚。"""
    root = out_dir.resolve()
    cand = candidate_root.resolve()
    allowed_set = {_norm_rel(p) for p in allowed_write_paths if str(p).strip()}
    if not allowed_set:
        raise AgenticExecutionError("MISSING_TARGET", "缺少批准的 allowed_write_paths")
    for p in allowed_set:
        if _is_frozen_feedback_path(p):
            raise AgenticExecutionError("FROZEN_FILE_TAMPERED", f"禁止将冻结路径纳入写入白名单：{p}")

    base = baseline_files if baseline_files is not None else execution_contract.workspace_files(root)
    after = execution_contract.workspace_files(cand)
    changed = _validate_candidate_paths(base, after, allowed_set)
    if not changed:
        raise AgenticExecutionError("NO_EFFECTIVE_CHANGE", "用户意见未产生有效代码改动")

    own_journal = journal_dir is None
    jdir = Path(journal_dir).resolve() if journal_dir is not None else Path(
        tempfile.mkdtemp(prefix="ideaflow-commit-journal-"))
    jdir.mkdir(parents=True, exist_ok=True)
    backup_dir = jdir / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    journal_path = jdir / "commit_journal.json"
    entries = []
    replaced: list[dict] = []
    try:
        for idx, rel in enumerate(changed):
            dst = file_scope.resolve_inside(root, rel)
            src = file_scope.resolve_inside(cand, rel)
            existed = dst.is_file()
            bkp = backup_dir / f"{idx:04d}.bak"
            if existed:
                bkp.write_bytes(dst.read_bytes())
            entries.append({
                "index": idx, "rel": rel, "existed": existed,
                "backup": str(bkp) if existed else None,
                "src_exists": src.is_file(),
            })
        journal_path.write_text(json.dumps({"entries": entries}, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        for idx, entry in enumerate(entries):
            if fault_after_index is not None and idx == fault_after_index:
                raise OSError(f"INJECTED_COMMIT_IO_ERROR at index {idx}: {entry['rel']}")
            dst = file_scope.resolve_inside(root, entry["rel"])
            src = file_scope.resolve_inside(cand, entry["rel"])
            if entry["src_exists"]:
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}.{idx}")
                tmp.write_bytes(src.read_bytes())
                os.replace(tmp, dst)
            elif dst.exists():
                dst.unlink()
            replaced.append(entry)
        return changed
    except Exception:
        # 逆序回滚第 1..(N-1) 个已替换文件，保证受保护产品文件集合字节不变
        for entry in reversed(replaced):
            dst = file_scope.resolve_inside(root, entry["rel"])
            if entry["existed"] and entry["backup"]:
                bkp_bytes = Path(entry["backup"]).read_bytes()
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(f".{dst.name}.rollback.{os.getpid()}")
                tmp.write_bytes(bkp_bytes)
                os.replace(tmp, dst)
            elif not entry["existed"] and dst.exists():
                dst.unlink()
        raise
    finally:
        if own_journal:
            shutil.rmtree(jdir, ignore_errors=True)


def execute_feedback_repair_batch(out_dir: Path, spec: dict, build: dict, tasks: list[dict],
                                  allowed_write_paths: list[str], *, runner=None,
                                  timeout: int | None = None, journal_dir: Path | None = None,
                                  fault_after_index: int | None = None, failure=None) -> dict:
    """迭代级候选副本返修：所有任务在隔离副本完成并自检通过后一次性原子提交。"""
    root = out_dir.resolve()
    effective_timeout = _default_timeout() if timeout is None else timeout
    allowed_set = {_norm_rel(p) for p in allowed_write_paths if str(p).strip()}
    if not allowed_set:
        raise AgenticExecutionError("MISSING_TARGET", "feedback_repair 缺少 allowed_write_paths")
    for p in allowed_set:
        if _is_frozen_feedback_path(p):
            raise AgenticExecutionError("FROZEN_FILE_TAMPERED", f"禁止修改冻结路径：{p}")

    with _workspace_lock(root):
        baseline = execution_contract.workspace_files(root)
        cand_parent = Path(tempfile.mkdtemp(prefix="ideaflow-feedback-cand-"))
        cand = cand_parent / "workspace"
        try:
            shutil.copytree(
                root, cand,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "*-wal", "*-shm"),
            )
            task_results = []
            for task in tasks:
                task_paths = [_norm_rel(p) for p in (task.get("write_paths") or []) if str(p).strip()]
                if not task_paths:
                    mod = match_module(build["scaffold"], task) or {}
                    if mod.get("file_path"):
                        task_paths = [_norm_rel(mod["file_path"])]
                if not task_paths or any(p not in allowed_set for p in task_paths):
                    raise AgenticExecutionError(
                        "PATH_VIOLATION",
                        f"任务 {task.get('task_id')} 写入路径超出批准范围：{task_paths}",
                    )
                scoped_task = dict(task, write_paths=task_paths)
                res = _execute(cand, spec, build, scoped_task, runner, effective_timeout,
                               feedback_repair=True, failure=failure)
                task_results.append({"task_id": task.get("task_id"), **res})
            changed = _validate_candidate_paths(baseline, execution_contract.workspace_files(cand),
                                                allowed_set)
            if not changed:
                raise AgenticExecutionError("NO_EFFECTIVE_CHANGE", "用户意见未产生有效代码改动")
            _self_check_candidate_files(cand, changed, build, timeout=effective_timeout)
            if (build.get("profile") or {}).get("capability") == "static_web":
                _probe_static(cand, spec, build, effective_timeout)
                if execution_contract.workspace_files(root) != baseline:
                    raise AgenticExecutionError("CONFLICT", "Workspace changed during static verification")
            committed = commit_candidate_files(
                root, cand, list(allowed_set), baseline_files=baseline,
                journal_dir=journal_dir, fault_after_index=fault_after_index,
            )
            return {
                "status": "passed",
                "changed_files": committed,
                "tasks": task_results,
            }
        finally:
            shutil.rmtree(cand_parent, ignore_errors=True)


def refresh_agentic_g1_controlled(root: Path, allowed_write_paths: list[str],
                                  baseline_files: dict[str, str]) -> list[str]:
    """受控 G1 刷新：仅校验批准文件集合内的变化后刷新 app_manifest.json，严禁重写冻结 cases。"""
    resolved = root.resolve()
    allowed_set = {_norm_rel(p) for p in allowed_write_paths if str(p).strip()}
    current = execution_contract.workspace_files(resolved)
    changed = _validate_candidate_paths(baseline_files, current, allowed_set | {"app_manifest.json"})
    refresh_agentic_g1(resolved)
    return changed


def _service_quality(root, spec, build, deadline):
    from project_adapters import WebAdapter
    from t_acc_pipeline import static_http_tools
    from web_quality_probes import evaluate_service
    _, run_cases = static_http_tools()
    profile = build["profile"]
    contract = scaffold_contract.derive_http_contract(spec, profile, root)
    adapter = WebAdapter()
    session = adapter.start(root, contract=profile["web"], timeout=max(.01, deadline - time.monotonic()))
    try:
        cases = [case for case in build["cases"]["cases"] if case.get("executor") == "browser"]
        results = run_cases(cases, root, deadline=deadline, web={
            "session": session, "adapter": adapter, "require_real_browser": True})
        return evaluate_service(root, profile["entry_file"], session, contract, results, deadline)
    finally:
        adapter.stop(session)


def verify_agentic_delivery(out_dir: Path, spec: dict, build: dict, *, timeout: int = 180) -> dict:
    """仅检查启动、单测冒烟和服务探活。正式验收由 run_t_acc 独立执行。"""
    root = out_dir.resolve()
    checks = []
    required = build.get("web_quality_policy") == "v2" and build["profile"]["capability"] == "web_service"
    quality = {"status": "blocked"} if required else None
    deadline = time.monotonic() + timeout
    try:
        with protect_files(root, tests=True):
            entry = build["scaffold"]["assembly"]["entry_file"]
            if not _entry_ok(root, entry):
                raise AgenticExecutionError("INVALID_ENTRY", entry)
            checks.append({"kind": "entry", "path": entry, "status": "passed"})
            if any((root / "tests").rglob("test_*.py")):
                cmd = [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                       "-p", "test_*.py", "-v"]
                proc = run_command(cmd, cwd=root, env=_env(root), timeout=timeout)
                stderr = _decode(proc.stderr)
                count = re.search(r"^Ran (\d+) tests? in ", stderr, re.M)
                ok = (proc.returncode == 0 and count and int(count[1]) > 0
                      and stderr.rstrip().endswith("\nOK"))
                checks.append({"kind": "unittest", "command": cmd, "exit_code": proc.returncode,
                               "status": "passed" if ok else "failed", "stderr_tail": stderr[-3000:],
                               "stdout_tail": _decode(proc.stdout)[-3000:]})
            elif build["profile"]["capability"] == "cli":
                raise AgenticExecutionError("NO_TESTS", "缺少 CLI 单元测试")
            if build["profile"]["capability"] == "web_service":
                checks.append(probe_upgrade(root, spec, build, deadline - time.monotonic()))
                if required:
                    quality = _service_quality(root, spec, build, deadline)
            elif build["profile"]["capability"] == "static_web":
                checks.append(_probe_static(root, spec, build, deadline - time.monotonic()))
    except (OSError, ValueError, RuntimeError, SyntaxError, subprocess.SubprocessError) as exc:
        checks.append({"kind": "error", "status": "failed", "detail": str(exc)})
    passed = all(row["status"] == "passed" for row in checks)
    path = file_scope.resolve_inside(root, "artifacts/agentic_delivery.json")
    result = {"kind": "smoke", "status": "passed" if passed else "failed", "checks": checks,
              "report_path": str(path), "exit_code": 0 if passed else 1}
    if required:
        result["web_quality"] = quality
        if quality["status"] != "passed":
            result.update(status="failed", exit_code=1 if quality["status"] == "failed" else 3)
    scaffold_contract.write_json(path, result)
    return result
