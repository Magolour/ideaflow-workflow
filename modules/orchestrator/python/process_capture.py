"""Noninteractive process capture using the existing CLI process-tree boundary."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def _tail_text(value, limit: int = 2000) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    text = str(value or "")
    return text[-limit:] if len(text) > limit else text


def _process_rows() -> list[dict]:
    """尽力而为地列出当前进程快照，用于超时诊断；失败不影响主流程。"""
    try:
        if os.name == "nt":
            completed = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            completed = subprocess.run(
                ["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    rows: list[dict] = []
    if os.name == "nt":
        for line in (completed.stdout or "").splitlines():
            parts = [part.strip('"') for part in line.split('","')]
            if len(parts) >= 2 and parts[1].strip().isdigit():
                rows.append({"pid": int(parts[1]), "ppid": None, "name": parts[0]})
    else:
        for line in (completed.stdout or "").splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                rows.append({"pid": int(parts[0]), "ppid": int(parts[1]),
                             "name": parts[2] if len(parts) > 2 else ""})
    return rows


def _process_tree(root_pid: int) -> list[dict]:
    rows = _process_rows()
    if not rows:
        return [{"pid": root_pid, "ppid": None, "name": ""}]
    by_pid = {row["pid"]: row for row in rows}
    children: dict[int, list[int]] = {}
    for row in rows:
        if row.get("ppid") is not None:
            children.setdefault(row["ppid"], []).append(row["pid"])
    tree: list[dict] = []
    seen: set[int] = set()
    pending = [root_pid]
    while pending:
        pid = pending.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        row = by_pid.get(pid)
        tree.append({"pid": pid,
                     "ppid": row.get("ppid") if row else None,
                     "name": row.get("name") if row else ""})
        pending.extend(children.get(pid, []))
    return tree


def _timeout_diagnostics(command, *, env, cwd, timeout, pid, stdout, stderr) -> dict:
    session = {"pid": pid, "cwd": str(cwd),
               "timeout_seconds": float(timeout)}
    if os.name != "nt":
        try:
            session["pgid"] = os.getpgid(pid)
        except OSError:
            pass
    return {
        "kind": "CLI_TIMEOUT",
        "timeout_seconds": float(timeout),
        "command": command if isinstance(command, str) else list(command),
        "cwd": str(cwd),
        "session": session,
        "process_tree": _process_tree(pid),
        "stdout_tail": _tail_text(stdout),
        "stderr_tail": _tail_text(stderr),
        "env_hint": {key: env.get(key) for key in ("PYTHONPATH", "PYTHONIOENCODING")
                     if key in env},
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def run_command(command, *, env, cwd, timeout):
    tree = None
    if os.name == 'nt':
        modules = str(Path(__file__).resolve().parents[2])
        if modules not in sys.path:
            sys.path.insert(0, modules)
        from requirements.ideaflow.cli_process import start_windows_tree
        process, tree = start_windows_tree(command, env=env, cwd=str(cwd),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        process.stdin = None
    else:
        process = subprocess.Popen(command, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   shell=isinstance(command, str), start_new_session=True)
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # 先抓进程树/会话，再结束整棵进程树并回收已产生的日志
            diagnostics = _timeout_diagnostics(
                command, env=env, cwd=cwd, timeout=timeout, pid=process.pid,
                stdout=b"", stderr=b"")
            if tree:
                if not tree.stop():
                    raise OSError('PROCESS_CLEANUP_FAILED: 无法确认任务进程树退出')
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                stdout, stderr = process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                stdout, stderr = b"", b""
            diagnostics["stdout_tail"] = _tail_text(stdout)
            diagnostics["stderr_tail"] = _tail_text(stderr)
            error = subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
            error.diagnostics = diagnostics
            raise error from None
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        if tree:
            tree.close()
