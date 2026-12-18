"""Noninteractive process capture using the existing CLI process-tree boundary."""
import os
from pathlib import Path
import signal
import subprocess
import sys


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
            if tree:
                if not tree.stop():
                    raise OSError('PROCESS_CLEANUP_FAILED: 无法确认任务进程树退出')
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            stdout, stderr = process.communicate(timeout=3)
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from None
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        if tree:
            tree.close()
