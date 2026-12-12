"""T-ACC runtime: snapshot, single venv, lock rules, budget and cleanup."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from tacc.runtime import (RuntimeFailure, cleanup, lock_entries,
                          prepare, run_command)


class LockRulesTest(unittest.TestCase):
    def test_missing_lock_is_input_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(RuntimeFailure) as raised:
                lock_entries(Path(folder))
            self.assertEqual("LOCK_MISSING", raised.exception.code)
            self.assertEqual(2, raised.exception.exit_code)

    def test_comment_only_lock_means_no_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requirements.lock").write_text("# 无依赖\n\n", encoding="utf-8")
            self.assertEqual([], lock_entries(root))

    def test_unlocked_requirement_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requirements.lock").write_text("requests>=2.0\n", encoding="utf-8")
            with self.assertRaises(RuntimeFailure) as raised:
                lock_entries(root)
            self.assertEqual("LOCK_INVALID", raised.exception.code)


class PrepareTest(unittest.TestCase):
    def test_snapshot_venv_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "中文 工程"
            source.mkdir()
            (source / "requirements.lock").write_text("# none\n", encoding="utf-8")
            (source / "app.py").write_text("print('ok')\n", encoding="utf-8")
            work = root / "work"
            evidence = root / "evidence"
            context = prepare(source, attempt_id="attempt-1", work_root=work,
                              evidence_dir=evidence,
                              deadline=time.monotonic() + 120)
            try:
                self.assertTrue(context.python_executable.is_file())
                self.assertTrue((context.project_root / "app.py").is_file())
                self.assertEqual("1", context.environment["PYTHONNOUSERSITE"])
                self.assertTrue((evidence / "runtime.json").is_file())
                self.assertTrue((evidence / "pip-check.log").is_file())
            finally:
                result = cleanup(context)
            self.assertEqual("ok", result["status"])
            self.assertFalse(context.venv_root.exists())
            self.assertFalse(context.project_root.exists())
            self.assertTrue((evidence / "cleanup.json").is_file())

    def test_runtime_mismatch_is_environment_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            (source / "requirements.lock").write_text("# none\n", encoding="utf-8")
            with self.assertRaises(RuntimeFailure) as raised:
                prepare(source, attempt_id="attempt-2", work_root=root / "work",
                        evidence_dir=root / "evidence",
                        deadline=time.monotonic() + 120,
                        required_python=">=99.0")
            self.assertEqual("RUNTIME_INCOMPATIBLE", raised.exception.code)


class CommandTest(unittest.TestCase):
    def test_timeout_returns_124(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = run_command(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                Path(folder), {"PATH": ""}, 0.5)
            self.assertEqual("timeout", result["exec_status"])
            self.assertEqual(124, result["exit_code"])


if __name__ == "__main__":
    unittest.main()
