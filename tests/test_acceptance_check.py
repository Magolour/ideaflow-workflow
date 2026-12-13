import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from acceptance_check import REPORT_NAME, run_acceptance  # noqa: E402


def block(command, codes=None, acc=None):
    return {"command": command, "expected_exit_codes": codes or [0],
            "covers_acceptance_ids": acc or ["ACC-01"]}


class AcceptanceCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def manifest(self, payload):
        (self.out / "app_manifest.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_missing_manifest_skips_without_blocking(self):
        report = run_acceptance(self.out)
        self.assertEqual(report["status"], "skipped")
        self.assertEqual(report["layers"]["functional"]["status"], "missing")
        self.assertTrue((self.out / REPORT_NAME).is_file())

    def test_functional_and_health_pass_and_write_report(self):
        command = ["python", "-c", "print('ok')"]
        self.manifest({"app_type": "cli",
                       "functional_check": block(command),
                       "health_check": {"mode": "cli_smoke", "command": command,
                                        "expected_exit_codes": [0]}})
        report = run_acceptance(self.out)
        self.assertEqual(report["status"], "passed")
        saved = json.loads((self.out / REPORT_NAME).read_text(encoding="utf-8"))
        self.assertEqual(saved["schema"], "ideaflow-acceptance/v1")
        self.assertEqual(saved["status"], "passed")

    def test_functional_failure_marks_t_acc_failed(self):
        self.manifest({"app_type": "cli",
                       "functional_check": block(["python", "-c", "import sys; sys.exit(4)"]),
                       "health_check": {"mode": "cli_smoke",
                                        "command": ["python", "-c", "print('ok')"],
                                        "expected_exit_codes": [0]}})
        report = run_acceptance(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["layers"]["functional"]["exit_code"], 4)

    def test_missing_functional_layer_is_skipped(self):
        self.manifest({"app_type": "cli",
                       "health_check": {"mode": "cli_smoke",
                                        "command": ["python", "-c", "print('ok')"],
                                        "expected_exit_codes": [0]}})
        report = run_acceptance(self.out)
        self.assertEqual(report["layers"]["functional"]["status"], "missing")
        self.assertEqual(report["status"], "passed")

    def test_report_path_can_be_redirected_out_of_project(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / REPORT_NAME
            run_acceptance(self.out, report_path=target)
            self.assertTrue(target.is_file())
        self.assertFalse((self.out / REPORT_NAME).exists())


if __name__ == "__main__":
    unittest.main()
