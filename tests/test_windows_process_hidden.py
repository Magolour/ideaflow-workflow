"""子进程不得再创建可见控制台窗口（否则每次运行都会弹出一堆终端）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = ROOT / "modules"
ORCH = MODULES / "orchestrator" / "python"
for path in (str(MODULES), str(ORCH), str(ROOT / "scripts")):
    if path not in sys.path:
        sys.path.insert(0, path)

import win_process  # noqa: E402
from requirements.ideaflow import cli_process  # noqa: E402

WINDOWS = os.name == "nt"


class HiddenWindowsChildTest(unittest.TestCase):
    def test_hidden_kwargs_disable_console_and_keep_group_flag(self):
        plain = win_process.hidden_process_kwargs()
        grouped = win_process.hidden_process_kwargs(new_group=True)
        if not WINDOWS:
            self.assertEqual(plain, {})
            self.assertEqual(grouped, {"start_new_session": True})
            return
        self.assertTrue(plain["creationflags"] & subprocess.CREATE_NO_WINDOW)
        self.assertIsNotNone(plain.get("startupinfo"))
        self.assertEqual(plain["startupinfo"].wShowWindow, subprocess.SW_HIDE)
        self.assertTrue(grouped["creationflags"] & subprocess.CREATE_NO_WINDOW)
        self.assertTrue(grouped["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP)

    def test_gate_passes_hidden_flags_to_inner_command(self):
        code = textwrap.dedent(
            """
            import json, subprocess, sys
            sys.path.insert(0, sys.argv[1])
            from requirements.ideaflow.cli_process import _GATE
            seen = {}
            def fake(command, **kwargs):
                seen.update(kwargs)
                return 0
            subprocess.call = fake
            sys.argv = ['-c', 'codebuddy']
            code = None
            try:
                exec(compile(_GATE, '<gate>', 'exec'), {'__name__': '__main__'})
            except SystemExit as exc:
                code = exc.code
            print(json.dumps({
                'code': code,
                'flags': seen.get('creationflags'),
                'hidden': bool(seen.get('startupinfo')),
            }))
            """
        )
        run_kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
        completed = subprocess.run(
            [sys.executable, "-I", "-S", "-c", code, str(MODULES)],
            input="+", capture_output=True, text=True, encoding="utf-8", timeout=30,
            **run_kwargs,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["code"], 0)
        if WINDOWS:
            self.assertTrue(int(payload["flags"] or 0) & subprocess.CREATE_NO_WINDOW)
            self.assertTrue(payload["hidden"])
        else:
            self.assertIsNone(payload["flags"])
            self.assertFalse(payload["hidden"])

    def test_functional_check_and_runtime_hide_children(self):
        import functional_check as fc
        from tacc import runtime
        for kwargs in (fc._hidden_windows_kwargs(new_group=True),
                       runtime.hidden_process_kwargs(new_group=True)):
            if not WINDOWS:
                self.assertEqual(kwargs, {"start_new_session": True})
                continue
            self.assertTrue(kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)
            self.assertTrue(kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP)
            self.assertEqual(kwargs["startupinfo"].wShowWindow, subprocess.SW_HIDE)

    def test_gate_constant_keeps_child_hidden(self):
        self.assertIn("CREATE_NO_WINDOW", cli_process._GATE)
        self.assertIn("SW_HIDE", cli_process._GATE)


if __name__ == "__main__":
    unittest.main()
