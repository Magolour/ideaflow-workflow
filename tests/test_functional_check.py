"""Functional checker regression tests (member 6).

The reference calculator is copied into a temp project so the tests never
touch the repository's eval fixtures.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import zipfile
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import functional_check as fc  # noqa: E402

CASE = ROOT / "cases" / "functional" / "calculator.case.json"
REFERENCE = ROOT / "eval" / "arith_ref.py"


class FunctionalCheckTest(unittest.TestCase):
    def test_cli_stream_line_endings(self):
        result = {"stdout": "one\ntwo\n", "stderr": "warning\r\n"}
        expect = {"stdout": "one\r\ntwo\r\n", "stderr": "warning\n",
                  "stdout_contains": "one\r\ntwo", "stderr_contains": "warning\n"}
        self.assertEqual([], fc.assert_step(expect, result))
        self.assertTrue(fc.assert_step({"stderr": "other\n"}, result))

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.project = self.tmp / "calculator"
        self.project.mkdir()
        shutil.copyfile(REFERENCE, self.project / "arith.py")
        self.out = self.tmp / "artifacts"

    def tearDown(self):
        self._tmp.cleanup()

    def run_check(self, attempt: str = "FC-1", case: Path = CASE) -> int:
        argv = ["--project", str(self.project), "--case", str(case),
                "--run-id", "RUN-T", "--attempt-id", attempt, "--out", str(self.out)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return fc.main(argv)

    def report(self, attempt: str = "FC-1") -> dict:
        return json.loads((self.out / attempt / "functional_report.json").read_text(encoding="utf-8"))

    def test_reference_calculator_passes_all_steps(self):
        self.assertEqual(0, self.run_check())
        report = self.report()
        self.assertEqual("passed", report["status"])
        steps = {item["step_id"]: item["status"] for item in report["cases"][0]["steps"]}
        for step_id in ("int-add", "negative-decimal", "division-half", "division-third",
                        "division-zero", "invalid-expression", "batch-400", "finite-400"):
            self.assertEqual("passed", steps[step_id], step_id)

    def test_wrong_output_formatting_is_rejected(self):
        target = self.project / "arith.py"
        target.write_text(target.read_text(encoding="utf-8").replace(
            'return str(int(round(value)))', 'return f"{value:.4f}"'), encoding="utf-8")
        self.assertEqual(1, self.run_check())
        report = self.report()
        self.assertEqual("failed", report["status"])
        step = next(item for item in report["cases"][0]["steps"] if item["step_id"] == "int-add")
        self.assertEqual("failed", step["status"])
        tickets = json.loads((self.out / "FC-1" / "repair_tickets.json").read_text(encoding="utf-8"))
        self.assertTrue(tickets)

    def test_numeric_and_finite_checks_both_reject_nan(self):
        target = self.project / "arith.py"
        text = target.read_text(encoding="utf-8").replace(
            "    if operator == \"+\":\n        result = a + b",
            "    if operator == \"+\":\n        result = float(\"nan\")")
        target.write_text(text, encoding="utf-8")
        self.assertEqual(1, self.run_check())
        report = self.report()
        step = next(item for item in report["cases"][0]["steps"] if item["step_id"] == "finite-400")
        self.assertEqual("failed", step["status"])
        batch = next(item for item in report["cases"][0]["steps"] if item["step_id"] == "batch-400")
        self.assertEqual("failed", batch["status"])

    def test_unknown_step_type_is_config_error(self):
        case = {"schema_version": "1.0", "case_id": "bad", "steps": [
            {"step_id": "x", "type": "http", "expect": {}}]}
        path = self.tmp / "bad.case.json"
        path.write_text(json.dumps(case), encoding="utf-8")
        self.assertEqual(2, self.run_check(case=path))

    def test_empty_steps_are_config_error(self):
        case = {"schema_version": "1.0", "case_id": "empty", "steps": []}
        path = self.tmp / "empty.case.json"
        path.write_text(json.dumps(case), encoding="utf-8")
        self.assertEqual(2, self.run_check(case=path))

    def test_zip_input_is_tested_and_hashed(self):
        archive = self.tmp / "release.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(self.project / "arith.py", "arith.py")
        argv = ["--project", str(archive), "--case", str(CASE), "--run-id", "RUN-T",
                "--attempt-id", "FC-ZIP", "--out", str(self.out), "--artifact", str(archive)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = fc.main(argv)
        self.assertEqual(0, code)
        report = json.loads((self.out / "FC-ZIP" / "functional_report.json").read_text(encoding="utf-8"))
        self.assertEqual("zip", report["source_kind"])
        self.assertEqual(fc.sha256_file(archive), report["artifact_sha256"])
        self.assertEqual("passed", report["status"])

    def test_project_tests_pass_and_fail(self):
        tests = self.project / "tests"
        tests.mkdir()
        (tests / "__init__.py").write_text("", encoding="utf-8")

        def write_test(expected: int) -> None:
            code = chr(10).join([
                "import unittest",
                "import arith",
                "",
                "class T(unittest.TestCase):",
                "    def test_add(self):",
                f"        self.assertEqual({expected}, arith.evaluate('3 + 4'))",
                "",
            ])
            (tests / "test_calc.py").write_text(code, encoding="utf-8")

        case = {"schema_version": "1.0", "case_id": "tests-only", "steps": [
            {"step_id": "project-tests", "type": "project_tests"}]}
        case_path = self.tmp / "project-tests.case.json"
        case_path.write_text(json.dumps(case), encoding="utf-8")

        write_test(7)
        self.assertEqual(0, self.run_check(attempt="FC-T1", case=case_path))
        report = json.loads((self.out / "FC-T1" / "functional_report.json").read_text(encoding="utf-8"))
        self.assertEqual("passed", report["cases"][0]["steps"][0]["status"])

        write_test(8)
        self.assertEqual(1, self.run_check(attempt="FC-T2", case=case_path))
        report = json.loads((self.out / "FC-T2" / "functional_report.json").read_text(encoding="utf-8"))
        self.assertEqual("failed", report["cases"][0]["steps"][0]["status"])

    def test_project_tests_without_tests_is_not_verified(self):
        case = {"schema_version": "1.0", "case_id": "no-tests", "steps": [
            {"step_id": "project-tests", "type": "project_tests"}]}
        case_path = self.tmp / "no-tests.case.json"
        case_path.write_text(json.dumps(case), encoding="utf-8")
        self.assertEqual(1, self.run_check(attempt="FC-NT", case=case_path))
        report = json.loads((self.out / "FC-NT" / "functional_report.json").read_text(encoding="utf-8"))
        self.assertEqual("not_verified", report["cases"][0]["steps"][0]["status"])

    def test_timeout_is_not_verified_not_passed(self):
        case = {"schema_version": "1.0", "case_id": "timeout", "steps": [
            {"step_id": "sleep", "type": "cli",
             "argv": ["{python}", "-c", "import time; time.sleep(5)"],
             "timeout_seconds": 1, "expect": {"exit_code": {"not": 0}}}]}
        case_path = self.tmp / "timeout.case.json"
        case_path.write_text(json.dumps(case), encoding="utf-8")
        self.assertEqual(1, self.run_check(attempt="FC-TO", case=case_path))
        report = json.loads((self.out / "FC-TO" / "functional_report.json").read_text(encoding="utf-8"))
        self.assertEqual("not_verified", report["cases"][0]["steps"][0]["status"])

    def test_http_server_case_with_extract_and_dependency(self):
        server_code = chr(10).join([
            "import json, os",
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer",
            "ITEMS = {}",
            "class Handler(BaseHTTPRequestHandler):",
            "    def _send(self, code, payload):",
            "        body = json.dumps(payload).encode()",
            "        self.send_response(code)",
            "        self.send_header('Content-Type', 'application/json')",
            "        self.send_header('Content-Length', str(len(body)))",
            "        self.end_headers(); self.wfile.write(body)",
            "    def do_GET(self):",
            "        if self.path == '/health':",
            "            return self._send(200, {'ok': True})",
            "        if self.path.startswith('/items/'):",
            "            item = ITEMS.get(self.path.rsplit('/', 1)[-1])",
            "            return self._send(200, item) if item else self._send(404, {'error': 'missing'})",
            "        self._send(404, {'error': 'missing'})",
            "    def do_POST(self):",
            "        length = int(self.headers.get('Content-Length', '0'))",
            "        data = json.loads(self.rfile.read(length) or b'{}')",
            "        if not data.get('title'):",
            "            return self._send(400, {'error': 'invalid'})",
            "        item_id = str(len(ITEMS) + 1)",
            "        ITEMS[item_id] = {'id': int(item_id), 'title': data['title']}",
            "        self._send(201, ITEMS[item_id])",
            "    def log_message(self, *args):",
            "        pass",
            "port = int(os.environ.get('PORT') or 8000)",
            "ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()",
        ])
        (self.project / "server.py").write_text(server_code, encoding="utf-8")
        case = {"schema_version": "1.1", "cases": [{
            "case_id": "http-core",
            "server": {"argv": ["{python}", "server.py"], "ready_path": "/health",
                       "timeout_seconds": 10},
            "steps": [
                {"step_id": "create", "type": "http", "method": "POST", "path": "/items",
                 "json": {"title": "milk"}, "extract": {"item_id": "id"},
                 "expect": {"status": 201, "json_path": {"path": "id", "equals": 1}}},
                {"step_id": "read", "type": "http", "method": "GET",
                 "path": "/items/{{item_id}}",
                 "expect": {"status": 200, "json_path": {"path": "title", "equals": "milk"}}},
                {"step_id": "invalid", "type": "http", "method": "POST", "path": "/items",
                 "json": {"title": ""},
                 "expect": {"status": 400, "json_path": {"path": "error", "equals": "invalid"}}},
            ],
        }]}
        case_path = self.tmp / "http.case.json"
        case_path.write_text(json.dumps(case), encoding="utf-8")
        self.assertEqual(0, self.run_check(attempt="FC-HTTP", case=case_path))
        report = json.loads((self.out / "FC-HTTP" / "functional_report.json").read_text(encoding="utf-8"))
        steps = {item["step_id"]: item["status"] for item in report["cases"][0]["steps"]}
        self.assertEqual({"create": "passed", "read": "passed", "invalid": "passed"}, steps)

    def test_dependency_failure_marks_following_not_verified(self):
        case = {"schema_version": "1.1", "cases": [{
            "case_id": "dep",
            "steps": [
                {"step_id": "first", "type": "cli", "argv": ["arith.py", "3 + 4"],
                 "expect": {"exit_code": 0, "stdout": "999"}},
                {"step_id": "second", "type": "cli", "argv": ["arith.py", "3 + 4"],
                 "depends_on": ["first"], "expect": {"exit_code": 0, "stdout": "7"}},
            ],
        }]}
        case_path = self.tmp / "dep.case.json"
        case_path.write_text(json.dumps(case), encoding="utf-8")
        self.assertEqual(1, self.run_check(attempt="FC-DEP", case=case_path))
        report = json.loads((self.out / "FC-DEP" / "functional_report.json").read_text(encoding="utf-8"))
        steps = {item["step_id"]: item["status"] for item in report["cases"][0]["steps"]}
        self.assertEqual("failed", steps["first"])
        self.assertEqual("not_verified", steps["second"])

    def test_attempt_evidence_cannot_be_overwritten(self):
        self.assertEqual(0, self.run_check())
        before = (self.out / "FC-1" / "functional_report.json").read_bytes()
        self.assertEqual(2, self.run_check())
        self.assertEqual(before, (self.out / "FC-1" / "functional_report.json").read_bytes())


if __name__ == "__main__":
    unittest.main()
