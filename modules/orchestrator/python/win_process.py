"""Non-interactive child processes must never open a visible Windows console."""
from __future__ import annotations

import os
import subprocess


def hidden_process_kwargs(*, new_group: bool = False) -> dict:
    if os.name != "nt":
        return {"start_new_session": True} if new_group else {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": flags, "startupinfo": info}


def replace_with_retry(source, target):
    import time
    for attempt in range(5):
        try:
            return os.replace(source, target)
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(.025 * 2 ** attempt)


def run_managed_tree(command, *, cwd=None, env=None, timeout=None, input=None,
                     capture_output=True, text=False, encoding=None, errors='strict',
                     stdin=None, check=False, **options):
    """Captured commands only. The Windows launcher waits for Job assignment."""
    import signal
    import sys
    from pathlib import Path
    if not capture_output or stdin not in (None, subprocess.DEVNULL):
        raise ValueError('managed commands require captured pipes')
    payload = input.encode(encoding or 'utf8') if isinstance(input, str) else input
    job = None
    argv = command
    if os.name == 'nt':
        modules = str(Path(__file__).resolve().parents[2])
        if modules not in sys.path:
            sys.path.insert(0, modules)
        from requirements.ideaflow.cli_process import _WindowsJob, _GATE
        args = ['--ideaflow-raw-command', command] if isinstance(command, str) else command
        argv = [sys.executable, '-I', '-S', '-c', _GATE, *args]
        payload = b'+' + (payload or b'')
    options.update(hidden_process_kwargs(new_group=True))
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    try:
        if os.name == 'nt':
            try:
                job = _WindowsJob()
                job.assign(proc)
            except OSError:
                if job:
                    job.close()
                job = None
        try:
            out, err = proc.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if os.name == 'nt':
                if not job or not job.stop():
                    subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                                   capture_output=True, timeout=5, **hidden_process_kwargs())
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            exc.output, exc.stderr = proc.communicate(timeout=5)
            raise
    finally:
        if job:
            job.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if text or encoding:
        def decode(raw):
            try:
                return raw.decode(encoding or 'utf8')
            except UnicodeDecodeError:
                return raw.decode('gbk' if os.name == 'nt' else 'utf8', errors)
        out, err = decode(out), decode(err)
    result = subprocess.CompletedProcess(command, proc.returncode, out, err)
    if check:
        result.check_returncode()
    return result
