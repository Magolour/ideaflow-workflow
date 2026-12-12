"""Trusted baseline freeze CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "freeze_baseline.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_run_t_acc import build_sample_project  # noqa: E402


def freeze(workspace: Path, spec: Path, out: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--workspace", str(workspace),
         "--spec", str(spec), "--out", str(out), "--approved-by", "human:test",
         *extra],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )


class FreezeBaselineTest(unittest.TestCase):
    def test_writes_baseline_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            out = root / "baseline.json"
            result = freeze(workspace, spec, out)
            self.assertEqual(0, result.returncode, result.stderr)
            baseline = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(baseline["baseline_id"].startswith("BASELINE-"))
            self.assertEqual(1, baseline["version"])
            self.assertTrue(baseline["protected_files"])
            self.assertEqual("human:test", baseline["approval"]["approved_by"])

    def test_rejects_baseline_inside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            result = freeze(workspace, spec, workspace / "baseline.json")
            self.assertEqual(2, result.returncode)
            self.assertIn("工程目录之外", result.stderr)

    def test_refuses_to_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            out = root / "baseline.json"
            out.write_text("keep", encoding="utf-8")
            result = freeze(workspace, spec, out)
            self.assertEqual(2, result.returncode)
            self.assertEqual("keep", out.read_text(encoding="utf-8"))

    def test_missing_case_mapping_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace, spec = build_sample_project(root)
            (workspace / "tests" / "t_acc_cases.json").unlink()
            result = freeze(workspace, spec, root / "baseline.json")
            self.assertEqual(2, result.returncode)
            self.assertIn("cases", result.stderr)


if __name__ == "__main__":
    unittest.main()
