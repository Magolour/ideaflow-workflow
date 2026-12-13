import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from t_acc_pipeline import run_t_acc  # noqa: E402


class TAccPipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.out = Path(self.tmp.name) / "out"
        self.out.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_runner_falls_back_to_lightweight_report(self):
        with patch("t_acc_pipeline.resolve_runner", return_value=None):
            report = run_t_acc(self.out)
        self.assertEqual(report["runner"], "missing")
        self.assertEqual(report["status"], "skipped")
        self.assertTrue((self.out / "acceptance_report.json").is_file())

    def _write_runner(self, body: str) -> Path:
        path = Path(self.tmp.name) / "run_t_acc.py"
        path.write_text(body, encoding="utf-8")
        return path

    def test_runner_exit_zero_writes_report_and_passes(self):
        runner = self._write_runner(
            "import json, sys\n"
            "out = sys.argv[sys.argv.index('--out') + 1]\n"
            "json.dump({'schema': 'ideaflow-acceptance/v1', 'layers': {}}, open(out, 'w'))\n")
        with patch("t_acc_pipeline.resolve_runner", return_value=runner):
            report = run_t_acc(self.out)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["runner"], str(runner))

    def test_runner_nonzero_is_failure_and_report_still_written(self):
        runner = self._write_runner("import sys\nsys.exit(3)\n")
        with patch("t_acc_pipeline.resolve_runner", return_value=runner):
            report = run_t_acc(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["exit_code"], 3)
        self.assertTrue((self.out / "acceptance_report.json").is_file())

    def test_exit_code_two_is_reported_as_usage_failure(self):
        runner = self._write_runner("import sys\nsys.exit(2)\n")
        with patch("t_acc_pipeline.resolve_runner", return_value=runner):
            report = run_t_acc(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["exit_code"], 2)


if __name__ == "__main__":
    unittest.main()
