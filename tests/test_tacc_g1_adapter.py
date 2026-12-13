"""Adapter from the v2 app manifest to the legacy G1 manifest."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from tacc.g1_adapter import adapt


class G1AdapterTest(unittest.TestCase):
    def test_maps_entry_health_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            (project / "src" / "calc").mkdir(parents=True)
            (project / "src" / "calc" / "cli.py").write_text("print('ok')\n", encoding="utf-8")
            (project / "requirements.lock").write_text("# none\n", encoding="utf-8")
            manifest = {
                "manifest_id": "MAN-1", "app_name": "calc", "spec_id": "SPEC-1",
                "app_type": "cli",
                "entrypoint": {"path": "src/calc/cli.py",
                               "start_command": ["python", "-m", "calc.cli"]},
                "dependencies": {"runtime": "python>=3.11"},
                "health_check": {"mode": "cli_smoke",
                                 "command": ["python", "-m", "calc.cli", "--help"],
                                 "expected_stdout_contains": "usage"},
            }
            legacy = adapt(manifest, project, actual_python="3.13.9")
            self.assertEqual("src/calc/cli.py", legacy["entry"])
            self.assertEqual(["python", "-m", "calc.cli"], legacy["run_cmd"])
            self.assertEqual(["python", "-m", "calc.cli", "--help"], legacy["smoke_cmd"])
            self.assertEqual("usage", legacy["smoke_expect_stdout"])
            self.assertEqual(">=3.11", legacy["python_version"])
            self.assertEqual("cli", legacy["artifact_type"])
            paths = {row["path"] for row in legacy["files"]}
            self.assertIn("src/calc/cli.py", paths)
            self.assertIn("requirements.lock", paths)
            self.assertEqual(64, len(legacy["lock_sha256"]))

    def test_http_health_becomes_probe_path(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            manifest = {
                "manifest_id": "MAN-2", "app_name": "svc", "spec_id": "SPEC-2",
                "app_type": "service",
                "entrypoint": {"path": "app.py", "start_command": ["python", "app.py"]},
                "dependencies": {"runtime": "python==3.11"},
                "health_check": {"mode": "http_get",
                                 "url": "http://127.0.0.1:8000/health?full=1"},
            }
            legacy = adapt(manifest, project, actual_python="3.11.9")
            self.assertEqual("/health", legacy["health_path"])
            self.assertEqual("==3.11", legacy["python_version"])
            self.assertNotIn("smoke_cmd", legacy)


if __name__ == "__main__":
    unittest.main()
