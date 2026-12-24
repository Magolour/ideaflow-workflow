"""T-ACC shared runtime: one snapshot, one venv and one execution budget.

Only this module creates environments seen by the gate.  Case runners,
functional checks and G1 receive a :class:`RuntimeContext` and must use its
interpreter, environment and project snapshot instead of preparing their own.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import venv
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ORCHESTRATOR = Path(__file__).resolve().parents[2] / "modules/orchestrator/python"
if str(ORCHESTRATOR) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR))
from delivery_files import excluded, snapshot_ignore
from win_process import hidden_process_kwargs

LOCK_LINE = re.compile(
    r"^[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==[A-Za-z0-9_.+!-]+$"
)
MAX_CAPTURE = 200_000
CONTEXT_VERSION = "1.0"


class RuntimeFailure(RuntimeError):
    """Environment or input failure that must stop the attempt."""

    def __init__(self, code: str, message: str, exit_code: int) -> None:
        self.code = code
        self.exit_code = exit_code
        super().__init__(message)


@dataclass(frozen=True)
class Limits:
    install_timeout: float = 180.0
    command_timeout: float = 120.0
    output_bytes: int = MAX_CAPTURE


@dataclass
class RuntimeContext:
    attempt_id: str
    project_root: Path
    project_sha256: str
    venv_root: Path
    python_executable: Path
    python_version: str
    environment: dict[str, str]
    lock_sha256: str
    import_roots: tuple[Path, ...]
    runtime_data_dir: Path
    evidence_dir: Path
    deadline: float
    limits: Limits
    context_version: str = CONTEXT_VERSION

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def command_timeout(self, requested: float | None = None) -> float:
        remaining = self.remaining()
        if remaining <= 0:
            return 0.0
        if requested is None or requested <= 0:
            return min(self.limits.command_timeout, remaining)
        return min(float(requested), remaining)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if excluded(relative):
            continue
        digest.update(relative.as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def lock_entries(project_root: Path) -> list[str]:
    lock = project_root / "requirements.lock"
    if not lock.is_file():
        raise RuntimeFailure("LOCK_MISSING", "缺少 requirements.lock", 2)
    try:
        lines = [line.strip() for line in lock.read_text(encoding="utf-8").splitlines()]
    except OSError as error:
        raise RuntimeFailure("LOCK_INVALID", f"requirements.lock 不可读：{error}", 2) from None
    entries = [line for line in lines if line and not line.lstrip().startswith("#")]
    invalid = [line for line in entries if not LOCK_LINE.fullmatch(line)]
    if invalid:
        raise RuntimeFailure(
            "LOCK_INVALID",
            "锁文件必须逐行使用 name==version：" + "; ".join(invalid[:3]),
            2,
        )
    return entries


def clean_env(python: Path) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("PYTHON", "PIP_", "CONDA", "VIRTUAL_ENV"))
        and not any(word in key.upper()
                    for word in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))
    }
    env.update(
        PYTHONIOENCODING="utf-8",
        PYTHONUTF8="1",
        PYTHONUNBUFFERED="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        PIP_CONFIG_FILE=os.devnull,
        PIP_DISABLE_PIP_VERSION_CHECK="1",
    )
    env["PATH"] = str(Path(python).parent) + os.pathsep + os.defpath
    env["VIRTUAL_ENV"] = str(Path(python).parent.parent)
    return env


def _drain(stream, sink: list[bytes], limit: int, state: dict[str, bool], key: str) -> None:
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


def _terminate_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10,
                           **hidden_process_kwargs())
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def run_command(argv: list[str], cwd: Path, env: dict[str, str],
                timeout: float, *, output_limit: int = MAX_CAPTURE) -> dict[str, Any]:
    """Run a command with a hard timeout, output cap and process-tree cleanup."""
    started = time.monotonic()
    if timeout <= 0:
        return {"argv": argv, "exit_code": 124, "exec_status": "timeout",
                "stdout": "", "stderr": "总预算已耗尽", "duration_ms": 0}
    kwargs: dict[str, Any] = hidden_process_kwargs(new_group=True)
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    except OSError as error:
        return {"argv": argv, "exit_code": 125, "exec_status": "spawn_error",
                "stdout": "", "stderr": f"{type(error).__name__}: {error}",
                "duration_ms": int((time.monotonic() - started) * 1000)}
    out: list[bytes] = []
    err: list[bytes] = []
    state: dict[str, bool] = {}
    threads = [
        threading.Thread(target=_drain, args=(proc.stdout, out, output_limit, state, "stdout"), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err, output_limit, state, "stderr"), daemon=True),
    ]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        code = 124
        _terminate_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    for thread in threads:
        thread.join(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    stdout = b"".join(out).decode("utf-8", errors="replace")
    stderr = b"".join(err).decode("utf-8", errors="replace")
    exec_status = "ok"
    if timed_out:
        exec_status = "timeout"
        stderr = (stderr + "\nTIMEOUT after %.1fs" % timeout).strip()
    elif state.get("stdout") or state.get("stderr"):
        exec_status = "output_limit"
    return {"argv": argv, "exit_code": code, "exec_status": exec_status,
            "stdout": stdout, "stderr": stderr,
            "duration_ms": int((time.monotonic() - started) * 1000)}


def _version_tuple(value: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", value)
    return tuple(int(part) for part in parts)


def _python_matches(requirement: str, actual: str) -> bool:
    match = re.search(r"(>=|<=|==|>|<)?\s*(\d+(?:\.\d+)*)", requirement)
    if not match:
        return True
    operator = match.group(1) or "=="
    wanted = _version_tuple(match.group(2))
    current = _version_tuple(actual)
    if match.group(1) is None and len(wanted) == 2:
        return current[:2] == wanted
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


def _venv_python(root: Path) -> Path:
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _copy_snapshot(source: Path, target: Path) -> None:
    shutil.copytree(source, target, ignore=snapshot_ignore(source))


def prepare(source: str | Path, *, attempt_id: str, work_root: str | Path,
            evidence_dir: str | Path, deadline: float,
            limits: Limits | None = None,
            required_python: str | None = None) -> RuntimeContext:
    """Create the one snapshot and venv used by every check in this attempt."""
    source_path = Path(source).resolve()
    if not source_path.is_dir():
        raise RuntimeFailure("WORKSPACE_MISSING", f"工程目录不存在：{source_path}", 2)
    limits = limits or Limits()
    work = Path(work_root).resolve()
    evidence = Path(evidence_dir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    evidence.mkdir(parents=True, exist_ok=True)

    entries = lock_entries(source_path)
    lock_hash = sha256_file(source_path / "requirements.lock")

    project = work / "project"
    if project.exists():
        shutil.rmtree(project)
    try:
        _copy_snapshot(source_path, project)
    except OSError as error:
        raise RuntimeFailure("SNAPSHOT_FAILED", f"无法固定工程快照：{error}", 3) from None

    venv_root = work / "venv"
    python = _venv_python(venv_root)
    try:
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(venv_root)
    except Exception as error:  # noqa: BLE001 - 建环境失败必须归为环境故障
        raise RuntimeFailure("VENV_CREATE_FAILED", f"创建 venv 失败：{error}", 3) from None

    env = clean_env(python)
    import_roots: list[Path] = []
    src = project / "src"
    if src.is_dir():
        import_roots.append(src)
    import_roots.append(project)
    env["PYTHONPATH"] = os.pathsep.join(str(root) for root in import_roots)

    if entries:
        result = run_command(
            [str(python), "-m", "pip", "install", "--no-input", "--only-binary=:all:",
             "--no-deps", "-r", str(project / "requirements.lock")],
            project, env, min(limits.install_timeout, max(deadline - time.monotonic(), 0.0)),
            output_limit=limits.output_bytes,
        )
        log = evidence / "install.log"
        log.write_text(
            "$ " + json.dumps(result["argv"]) + "\n" + result["stdout"] + result["stderr"],
            encoding="utf-8", errors="replace",
        )
        if result["exec_status"] != "ok" or result["exit_code"] != 0:
            raise RuntimeFailure(
                "DEPENDENCY_INSTALL_FAILED",
                f"锁定依赖安装失败：exit={result['exit_code']} status={result['exec_status']}",
                3,
            )
    check = run_command([str(python), "-m", "pip", "check"], project, env,
                        min(60.0, max(deadline - time.monotonic(), 0.0)),
                        output_limit=limits.output_bytes)
    (evidence / "pip-check.log").write_text(
        "$ " + json.dumps(check["argv"]) + "\n" + check["stdout"] + check["stderr"],
        encoding="utf-8", errors="replace",
    )
    if check["exec_status"] != "ok" or check["exit_code"] != 0:
        raise RuntimeFailure("DEPENDENCY_CHECK_FAILED",
                             f"pip check 失败：exit={check['exit_code']}", 3)

    version = run_command([str(python), "-c",
                           "import sys; print('.'.join(str(p) for p in sys.version_info[:3]))"],
                          project, env, 30.0, output_limit=4096)
    python_version = version["stdout"].strip() or "unknown"
    if required_python and not _python_matches(str(required_python), python_version):
        raise RuntimeFailure(
            "RUNTIME_INCOMPATIBLE",
            f"声明 Python {required_python}，实际 {python_version}",
            3,
        )

    data_dir = work / "data"
    data_dir.mkdir(exist_ok=True)
    context = RuntimeContext(
        attempt_id=attempt_id,
        project_root=project,
        project_sha256=tree_digest(project),
        venv_root=venv_root,
        python_executable=python,
        python_version=python_version,
        environment=env,
        lock_sha256=lock_hash,
        import_roots=tuple(import_roots),
        runtime_data_dir=data_dir,
        evidence_dir=evidence,
        deadline=deadline,
        limits=limits,
    )
    summary = {
        "context_version": context.context_version,
        "attempt_id": attempt_id,
        "project_root": str(project),
        "project_sha256": context.project_sha256,
        "venv_root": str(venv_root),
        "python_executable": str(python),
        "python_version": python_version,
        "lock_sha256": lock_hash,
        "import_roots": [str(root) for root in import_roots],
        "runtime_data_dir": str(data_dir),
        "deadline_in_seconds": round(max(deadline - time.monotonic(), 0.0), 1),
    }
    (evidence / "runtime.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return context


def _retry_readonly_delete(operation, path, error_info):
    """copytree preserves Windows read-only attributes, including on directories."""
    error = error_info[1]
    if (os.name != "nt" or not isinstance(error, PermissionError)
            or operation not in (os.unlink, os.remove, os.rmdir)):
        raise error
    attrs = os.lstat(path).st_file_attributes
    if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT or not attrs & stat.FILE_ATTRIBUTE_READONLY:
        raise error
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    operation(path)


def _remove_tree_with_retry(target: Path, *, attempts: int = 3, delay_seconds: float = 0.15) -> None:
    last_error: OSError | None = None
    for attempt in range(attempts):
        if not target.exists():
            return
        try:
            shutil.rmtree(target, onerror=_retry_readonly_delete)
            return
        except OSError as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(delay_seconds)
    if last_error is not None:
        raise last_error


def cleanup(context: RuntimeContext, *, keep_project: bool = False) -> dict[str, Any]:
    """Remove only the resources this attempt created and record the result."""
    removed: list[str] = []
    failed: list[str] = []
    targets = [context.venv_root]
    if not keep_project:
        targets.append(context.project_root)
    for target in targets:
        try:
            if target.exists():
                _remove_tree_with_retry(target)
            removed.append(str(target))
        except OSError as error:
            failed.append(f"{target}: {error}")
    payload = {
        "schema_version": "1.0",
        "attempt_id": context.attempt_id,
        "status": "ok" if not failed else "residual",
        "removed": removed,
        "failed": failed,
        "evidence_kept": str(context.evidence_dir),
    }
    path = context.evidence_dir / "cleanup.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return payload
