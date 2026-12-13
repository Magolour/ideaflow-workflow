import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

from manifest_probe import probe_manifest  # noqa: E402


def health(command, codes=None):
    return {"mode": "cli_smoke", "command": command, "expected_exit_codes": codes or [0]}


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
        self.write({"health_check": {"mode": "cli_smoke", "expected_exit_codes": [0]}})
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "invalid")
        self.assertIn("app_type", report["issues"][0])

    def test_health_check_runs_in_sandbox_and_passes(self):
        self.write({
            "app_type": "cli",
            "health_check": health(["python", "-c", "print('ok')"]),
            "user_journeys": [{"name": "smoke"}],
        })
        (self.out / "arith.py").write_text("print('hi')\n", encoding="utf-8")
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["exit_code"], 0)
        self.assertIn("ok", report["stdout_tail"])

    def test_nonzero_exit_marks_probe_failed(self):
        self.write({
            "app_type": "cli",
            "health_check": health(["python", "-c", "import sys; sys.exit(3)"]),
        })
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["exit_code"], 3)

    def test_http_mode_without_command_is_skipped(self):
        self.write({
            "app_type": "web",
            "health_check": {"mode": "http_get", "url": "http://127.0.0.1:1/",
                             "expected_exit_codes": [0]},
        })
        report = probe_manifest(self.out)
        self.assertEqual(report["status"], "skipped")

    def test_probe_leaves_no_temp_sandbox_behind(self):
        self.write({"app_type": "cli", "health_check": health(["python", "-c", "print(1)"])})
        before = {path.name for path in Path(tempfile.gettempdir()).glob("ideaflow-probe-*")}
        probe_manifest(self.out)
        after = {path.name for path in Path(tempfile.gettempdir()).glob("ideaflow-probe-*")}
        self.assertEqual(after - before, set())


if __name__ == "__main__":
    unittest.main()
