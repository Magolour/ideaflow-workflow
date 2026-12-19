"""一次需求任务共享取消信号，每次 CLI 调用独占进程树。"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

from .contracts import ContractError


class CliControl:
    def __init__(self, *, track_attempt=False):
        self.diagnostics = CliDiagnostics() if track_attempt else None
        self.cancelled = threading.Event()
        self.failed_cleanup = threading.Event()
        self.lock = threading.Lock()
        self.active = {}

    def check(self):
        if self.failed_cleanup.is_set():
            raise ContractError("CLI_CLEANUP_FAILED", "无法确认 CLI 进程树退出", "transport")
        if self.cancelled.is_set():
            raise ContractError("CLI_CANCELLED", "已请求停止讨论", "transport")

    def snapshot(self):
        with self.lock:
            return [{**{k: v for k, v in row.items() if k != "start"},
                     "elapsed_ms": int((time.monotonic() - row["start"]) * 1000)}
                    for row in self.active.values()]


# 先等待一个字节。父进程把启动器加入 Job Object 后才允许它创建实际 CLI。
# os.read 不预读后面的 JSON，子进程直接继承余下的标准输入。
# 启动器自身以 CREATE_NO_WINDOW 运行；若它再启动子进程时不隐藏窗口，
# Windows 会为该子进程新建一个可见控制台，表现为每次调用弹出一堆终端。
_GATE = """
import os, subprocess, sys
if os.read(0, 1) != b'+':
    sys.exit(1)
command = sys.argv[2] if sys.argv[1:2] == ['--ideaflow-raw-command'] else sys.argv[1:]
options = {}
if os.name == 'nt':
    options['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    options['startupinfo'] = info
sys.exit(subprocess.call(command, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, **options))
"""


def _hidden_startupinfo():
    if os.name != "nt":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


def hidden_process_kwargs(*, new_group: bool = False) -> dict:
    if os.name != "nt":
        return {"start_new_session": True} if new_group else {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return {"creationflags": flags, "startupinfo": _hidden_startupinfo()}


class _WindowsJob:
    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w
        self.c = c
        self.api = c.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (
            ("CreateJobObjectW", [c.c_void_p, w.LPCWSTR], w.HANDLE),
            ("AssignProcessToJobObject", [w.HANDLE, w.HANDLE], w.BOOL),
            ("TerminateJobObject", [w.HANDLE, w.UINT], w.BOOL),
            ("QueryInformationJobObject", [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p], w.BOOL),
            ("SetInformationJobObject", [w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL),
            ("CloseHandle", [w.HANDLE], w.BOOL),
        ):
            fn = getattr(self.api, name)
            fn.argtypes, fn.restype = args, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION.BasicLimitInformation.LimitFlags
        limits = c.create_string_buffer(144 if c.sizeof(c.c_void_p) == 8 else 112)
        w.DWORD.from_buffer(limits, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, limits, c.sizeof(limits)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise self.c.WinError(self.c.get_last_error())

    def stop(self):
        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION.ActiveProcesses
        info = self.c.create_string_buffer(48)
        deadline = time.monotonic() + 4
        while self.api.QueryInformationJobObject(self.handle, 1, info, len(info), None):
            if not self.c.c_uint32.from_buffer(info, 40).value:
                return True
            if time.monotonic() >= deadline or not self.api.TerminateJobObject(self.handle, 1):
                break
            time.sleep(.02)
        return False

    def close(self):
        self.api.CloseHandle(self.handle)


def start_windows_tree(command, **kwargs):
    """Launch a noninteractive command only after its parent belongs to the Job."""
    tree = _WindowsJob()
    process = None
    try:
        if isinstance(command, str):
            command = ['--ideaflow-raw-command', command]
        process = subprocess.Popen([sys.executable, "-I", "-S", "-c", _GATE, *command],
                                   stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
                                   startupinfo=_hidden_startupinfo(), **kwargs)
        tree.assign(process)
        with process.stdin:
            process.stdin.write(b"+")
        return process, tree
    except BaseException:
        tree.close()
        if process is not None:
            process.stdin.close()
            process.kill()
            process.wait(timeout=5)
        raise


def _stop_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        deadline = time.monotonic() + .4
        while time.monotonic() < deadline:
            process.poll()
            os.killpg(process.pid, 0)
            time.sleep(.02)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=3)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            os.killpg(process.pid, 0)
            time.sleep(.03)
    except ProcessLookupError:
        return True
    return False


_EVENTS = {"thread.started": "会话已建立", "turn.started": "正在生成",
           "item.started": "正在处理", "item.completed": "已收到一项输出",
           "turn.completed": "生成完成", "turn.failed": "生成失败"}


class CliDiagnostics:
    def __init__(self):
        self.summary = ""
        self.failure = None
        self.last_event = "none"
        self.reconnects = 0
        self.reconnecting_since = None

    def observe(self, obj):
        kind = obj.get("type") or obj.get("event")
        if not isinstance(kind, str):
            return
        if kind in _EVENTS or kind in {"step_update", "result", "error"}:
            self.last_event = kind
        item = obj.get("item")
        if kind in {"turn.started", "turn.completed", "item.started"} or (
                kind == "item.completed" and isinstance(item, dict) and item.get("type") != "error"):
            self.reconnecting_since = None
        if kind == "result":
            result = obj.get("result")
            if isinstance(result, dict) and str(result.get("status")).upper() == "ERROR":
                self.classify(str(result.get("error")))
        if kind not in {"error", "turn.failed"}:
            return
        message = str(obj.get("message") or obj.get("error") or "")
        self.classify(message)
        if message.lower().startswith("reconnecting"):
            self.reconnects += 1
            now = time.monotonic()
            if self.reconnecting_since is None:
                self.reconnecting_since = now
            elif now - self.reconnecting_since >= 30 and not self.failure:
                self.failure = "CLI_NETWORK_UNAVAILABLE"

    def classify(self, message):
        if re.search(r"(?:os error|winerror) 10013\b|socket in a way forbidden by its access permissions", message, re.I):
            self.failure = "CLI_NETWORK_DENIED"
        elif re.search(r"auth(?:entication)? timed out|authentication required|\b(?:HTTP|status)[: ]+(?:401|403)\b", message, re.I):
            self.failure = "CLI_AUTH_REQUIRED"
        elif re.search(r"insufficient[_ ]quota|insufficient balance|\b(?:HTTP|status)[: ]+402\b", message, re.I):
            self.failure = "CLI_QUOTA_EXHAUSTED"
        elif re.search(r"eligibility check failed[^\n]*\bEOF\b", message, re.I):
            self.failure = "CLI_NETWORK_UNAVAILABLE"


def run_cli(command, request, cwd, profile, stage, role, control):
    control.check()
    diagnostic = control.diagnostics
    key = uuid.uuid4().hex
    row = dict(role=role, stage=stage, profile=profile.profile_id, model=profile.model,
               start=time.monotonic(), stdout_bytes=0, stderr_bytes=0, event="正在启动", stdin="pending")
    output = bytearray()
    errors = bytearray()
    overflow = threading.Event()
    limit = 16 * 1024 * 1024

    def drain(stream, channel):
        pending = b""
        with stream:
            while chunk := stream.read1(16384):
                with control.lock:
                    row[channel + "_bytes"] += len(chunk)
                if channel == "stderr":
                    if len(errors) < 64 * 1024:
                        errors.extend(chunk[:64 * 1024 - len(errors)])
                    continue
                if len(output) + len(chunk) > limit:
                    overflow.set()
                    continue
                output.extend(chunk)
                # 不向浏览器转发原始提示、模型推理、错误文本或凭据。
                event = "正在接收答复"
                if profile.protocol == "codex-jsonl" or (diagnostic and profile.protocol == "agy-jsonl"):
                    *lines, pending = (pending + chunk).split(b"\n")
                    pending = pending[-65536:]
                    for line in lines:
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict):
                                event = _EVENTS.get(str(obj.get("type")), event)
                                if diagnostic:
                                    diagnostic.observe(obj)
                        except (ValueError, RecursionError):
                            pass
                with control.lock:
                    row["event"] = event

    def feed(stream, data):
        try:
            with stream:
                stream.write(data)
            with control.lock:
                row["stdin"] = "sent"
        except OSError:
            with control.lock:
                row["stdin"] = "broken"

    win = os.name == "nt"
    tree = _WindowsJob() if win else None
    process = None
    threads = []
    with control.lock:
        control.active[key] = row
    try:
        control.check()
        argv = [sys.executable, "-I", "-S", "-c", _GATE, *command] if win else command
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=not win,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                   startupinfo=_hidden_startupinfo(),
                                   env={**os.environ, "PYTHONIOENCODING": "utf-8",
                                        "PYTHONUTF8": "1"})
        if tree:
            tree.assign(process)
        control.check()
        with control.lock:
            row.update(pid=process.pid, event="等待输出")
        data = (b"+" if win else b"") + request.encode("utf-8")
        for target, args in ((drain, (process.stdout, "stdout")), (drain, (process.stderr, "stderr")),
                             (feed, (process.stdin, data))):
            worker = threading.Thread(target=target, args=args, daemon=True)
            worker.start()
            threads.append(worker)
        while process.poll() is None:
            control.check()
            if overflow.is_set() or (diagnostic and diagnostic.failure):
                break
            if time.monotonic() - row["start"] >= profile.timeout:
                raise subprocess.TimeoutExpired(command, profile.timeout)
            control.cancelled.wait(.05)
    finally:
        exit_code = process.poll() if process else None
        stdin_state = row["stdin"]
        try:
            if process is not None:
                try:
                    clean = tree.stop() if tree else _stop_group(process)
                    if process.poll() is None and (not clean or not threads):
                        process.kill()
                    process.wait(timeout=4)
                    for worker in threads:
                        worker.join(2)
                    if not clean or any(worker.is_alive() for worker in threads):
                        control.failed_cleanup.set()
                except (OSError, subprocess.TimeoutExpired):
                    control.failed_cleanup.set()
                if not threads:
                    for stream in (process.stdin, process.stdout, process.stderr):
                        stream.close()
        finally:
            if tree:
                tree.close()
            with control.lock:
                control.active.pop(key, None)
            if diagnostic:
                if profile.protocol == "agy-jsonl" and exit_code and not diagnostic.failure:
                    diagnostic.classify(errors.decode("utf-8", "replace"))
                diagnostic.summary = (
                    f"{profile.protocol} elapsed={time.monotonic() - row['start']:.1f}s "
                    f"stdin={stdin_state} stdout_bytes={row['stdout_bytes']} stderr_bytes={row['stderr_bytes']} "
                    f"event={diagnostic.last_event} reconnects={diagnostic.reconnects}"
                    + (f" exit_code={exit_code}" if exit_code is not None else ""))
        control.check()
    if diagnostic and diagnostic.failure:
        raise ContractError(diagnostic.failure, diagnostic.summary, stage)
    if overflow.is_set():
        raise ContractError("CLI_OUTPUT_LIMIT", f"{role} 输出超过 16 MiB", stage)
    return subprocess.CompletedProcess(command, process.returncode,
                                       output.decode("utf-8", "replace"),
                                       errors.decode("utf-8", "replace"))
