"""T-ACC runtime: snapshot, single venv, lock rules, budget and cleanup."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from tacc.runtime import (RuntimeFailure, clean_env, cleanup, lock_entries,
                          prepare, run_command)


class CleanEnvTest(unittest.TestCase):
    def test_functional_children_decode_utf8_on_windows(self) -> None:
        env = clean_env(Path(sys.executable))
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(env["PYTHONUTF8"], "1")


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
    def test_cleanup_readonly_snapshot_preserves_source(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            context = SimpleNamespace(attempt_id="readonly", evidence_dir=root,
                                      project_root=root / "project", venv_root=root / "venv")
            nested = root / "source" / "replay"
            nested.mkdir(parents=True)
            data = nested / "data"
            data.write_bytes(b"test")
            try:
                if os.name == "nt":
                    data.chmod(stat.S_IREAD)
                    nested.chmod(stat.S_IREAD)
                shutil.copytree(nested.parent, context.project_root)
                result = cleanup(context)
                self.assertEqual("ok", result["status"])
                self.assertFalse(context.project_root.exists())
                self.assertEqual(b"test", data.read_bytes())
                if os.name == "nt":
                    for path in (data, nested):
                        self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
            finally:
                if os.name == "nt":
                    for path in (nested, data):
                        path.chmod(stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)

    def test_cleanup_recovers_after_transient_access_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            context = SimpleNamespace(attempt_id="transient", evidence_dir=root,
                                      project_root=root / "project", venv_root=root / "venv")
            context.project_root.mkdir()
            remove_tree = shutil.rmtree
            errors = iter([PermissionError("busy"), OSError("locked"), None])

            def transient(*args, **kwargs):
                error = next(errors)
                if error:
                    raise error
                return remove_tree(*args, **kwargs)

            with patch("tacc.runtime.shutil.rmtree", side_effect=transient), \
                    patch("tacc.runtime.time.sleep") as sleep:
                result = cleanup(context)
            self.assertEqual("ok", result["status"])
            self.assertFalse(context.project_root.exists())
            self.assertEqual(2, sleep.call_count)

    def test_persistent_access_error_stays_residual(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            context = SimpleNamespace(attempt_id="blocked", evidence_dir=root,
                                      project_root=root / "project", venv_root=root / "venv")
            context.project_root.mkdir()
            with patch("tacc.runtime.shutil.rmtree", side_effect=PermissionError("busy")):
                result = cleanup(context)
            self.assertEqual("residual", result["status"])
            self.assertIn("busy", result["failed"][0])
            self.assertTrue(context.project_root.exists())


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
                if os.name == "nt":
                    nested = context.project_root / "nested"
                    nested.mkdir()
                    file = nested / "data"
                    file.write_bytes(b"test")
                    file.chmod(stat.S_IREAD)
                    nested.chmod(stat.S_IREAD)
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
