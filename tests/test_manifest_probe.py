import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from manifest_probe import probe_manifest  # noqa: E402


class ManifestProbeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, payload):
        (self.out / "app_manifest.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_missing_manifest_is_reported_without_failure(self):
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "missing")

    def test_invalid_manifest_lists_required_fields(self):
        self.write({"health_check": "python -c \"print('ok')\""})
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "invalid")
        self.assertIn("product_type", report["issues"][0])

    def test_health_check_runs_in_sandbox_and_passes(self):
        self.write({
            "product_type": "cli",
            "health_check": "python -c \"print('ok')\"",
            "user_journeys": [{"name": "smoke"}],
        })
        (self.out / "arith.py").write_text("print('hi')\n", encoding="utf-8")
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["exit_code"], 0)
        self.assertIn("ok", report["stdout_tail"])

    def test_nonzero_exit_marks_probe_failed(self):
        self.write({
            "product_type": "cli",
            "health_check": "python -c \"import sys; sys.exit(3)\"",
        })
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["exit_code"], 3)


if __name__ == "__main__":
    unittest.main()
