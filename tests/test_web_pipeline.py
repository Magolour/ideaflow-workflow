"""Web generation, acceptance, failure-location and repair mechanism tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH) not in sys.path:
    sys.path.insert(0, str(ORCH))

import agentic_executor  # noqa: E402
import build_project  # noqa: E402
import project_adapters  # noqa: E402
import scaffold_contract  # noqa: E402
import tacc_repair  # noqa: E402
import web_project  # noqa: E402
import workbench_tacc  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "web_notes_pipeline"
STUB = FIXTURE / "browser_stub.py"
SPEC = FIXTURE / "spec.json"
PROFILE = FIXTURE / "profile.json"
TRANSCRIPT = FIXTURE / "transcript.json"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class WebServiceEntryTest(unittest.TestCase):
    def setUp(self):
        self.spec = _load(SPEC)
        self.contract = self.spec["delivery_contract"]
        self.contract.update(entry="http://127.0.0.1:8123/", start="python app.py",
                             required_artifacts=["README", "fallback.py"])

    def test_prepare_keeps_url_and_selects_script(self):
        frozen = json.dumps(self.spec)
        with tempfile.TemporaryDirectory() as tmp:
            result = agentic_executor.prepare_agentic(Path(tmp), self.spec)
            manifest = _load(Path(tmp) / "app_manifest.json")
        self.assertEqual(json.dumps(self.spec), frozen)
        self.assertEqual(result["scaffold"]["assembly"]["entry_file"], "app.py")
        self.assertEqual(manifest["entrypoint"]["path"], "app.py")
        self.assertEqual(manifest["entrypoint"]["url"], self.contract["entry"])
        self.assertEqual(manifest["web_runtime"]["start_command"][:2], ["python", "app.py"])
        self.assertIn("{port}", manifest["web_runtime"]["url"])

    def test_profile_checks_the_script_not_a_url_or_argument(self):
        scaffold = scaffold_contract.build_scaffold_contract(self.spec)
        profile = _load(PROFILE)
        profile["web"]["start_command"] = ["python3", "-u", "app.py"]
        web_project.validate_web_profile(self.spec, profile, scaffold)
        profile["web"]["start_command"] = ["python", "wrong.py", "app.py"]
        with self.assertRaisesRegex(web_project.WebProjectError, "WEB_ENTRY_MISMATCH"):
            web_project.validate_web_profile(self.spec, profile, scaffold)

    def test_script_precedence(self):
        self.contract["entry"] = "https://localhost:8443/"
        for start, artifacts, expected in [
            ("python3 -u src/server.py", ["other.py"], "src/server.py"),
            ("python -m service", ["README", "../bad.py", "server.py"], "server.py"),
            ("", ["README"], "main.py"),
        ]:
            with self.subTest(start=start):
                self.contract.update(start=start, required_artifacts=artifacts)
                scaffold = scaffold_contract.build_scaffold_contract(self.spec)
                self.assertEqual(scaffold["assembly"]["entry_file"], expected)

    def test_unsafe_script_cannot_fall_back_to_artifacts(self):
        for path in ("../evil.py", r"..\evil.py", "/evil.py", r"C:\evil.py", "bad?.py"):
            with self.subTest(path=path), self.assertRaisesRegex(
                    scaffold_contract.ScaffoldError, "UNSAFE_PATH"):
                self.contract["start"] = "python " + path
                scaffold_contract.build_scaffold_contract(self.spec)

    def test_static_entry_must_still_be_a_file(self):
        spec = _load(ROOT / "tests/fixtures/static_counter_pipeline/spec.json")
        spec["delivery_contract"].update(entry=self.contract["entry"], start="python app.py")
        with self.assertRaisesRegex(scaffold_contract.ScaffoldError, "UNSAFE_PATH"):
            scaffold_contract.build_scaffold_contract(spec)


class StaticWebFixturePipelineTest(unittest.TestCase):
    """单文件离线 Web：无后端、无 HTTP/fetch，以 file:// 执行真实浏览器交互。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fixture = ROOT / "tests" / "fixtures" / "static_counter_pipeline"
        self.spec = self.fixture / "spec.json"
        self.profile = self.fixture / "profile.json"
        self.transcript = self.fixture / "transcript.json"

    def test_static_single_file_build_and_tacc_run_real_browser(self):
        result = build_project.build(
            spec_path=self.spec, profile_path=self.profile, out_dir=self.root / "out",
            provider=build_project.TranscriptProvider(self.transcript),
            transcript_path=self.transcript)
        self.assertEqual(result["status"], "passed", result["checks"]["problems"])
        project = Path(result["project"])
        files = sorted(p.relative_to(project).as_posix()
                       for p in project.rglob("*") if p.is_file())
        self.assertIn("index.html", files)
        self.assertNotIn("main.py", files)
        manifest = _load(project / "app_manifest.json")
        self.assertEqual(manifest["delivery_contract"]["capability"], "static_web")
        self.assertEqual(manifest["delivery_contract"]["delivery"], "single_file")
        self.assertEqual(manifest["delivery_contract"]["entry"], "index.html")
        checks = result["checks"]["checks"]
        self.assertEqual(checks["status"], "passed", checks)
        rows = {row["id"]: row for row in checks["checks"]}
        self.assertEqual(rows["ui-inc"]["type"], "browser")
        self.assertEqual(rows["ui-inc"]["status"], "passed")
        steps = [step["action"] for step in rows["ui-inc"]["evidence"]["steps"]]
        self.assertEqual(steps[:4], ["goto", "click", "expect_text", "screenshot"])
        self.assertTrue(rows["ui-inc"]["evidence"]["screenshots"])

        baseline = self.root / "baseline-v1.json"
        frozen = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "freeze_baseline.py"),
             "--workspace", str(project), "--spec", str(self.spec),
             "--out", str(baseline), "--approved-by", "human:test",
             "--reason", "static fixture"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(frozen.returncode, 0, frozen.stderr)
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        env.pop("IDEAFLOW_BROWSER_DRIVER", None)
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "run_t_acc.py"),
             "--workspace", str(project), "--spec", str(self.spec),
             "--out", str(self.root / "tacc" / "attempts" / "attempt-01" / "acceptance_report.json"),
             "--baseline", str(baseline), "--attempt-id", "attempt-01"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        report = _load(self.root / "tacc" / "attempts" / "attempt-01" / "acceptance_report.json")
        self.assertEqual(report["status"], "passed")


class WebFixturePipelineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _env(self):
        return patch.dict(os.environ, {"IDEAFLOW_BROWSER_DRIVER": str(STUB)}, clear=False)

    def _build(self, out_name: str = "out") -> dict:
        with self._env():
            return build_project.build(
                spec_path=SPEC, profile_path=PROFILE, out_dir=self.root / out_name,
                provider=build_project.TranscriptProvider(TRANSCRIPT),
                transcript_path=TRANSCRIPT)

    def _freeze(self, project: Path, baseline: Path) -> None:
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "freeze_baseline.py"),
             "--workspace", str(project), "--spec", str(SPEC),
             "--out", str(baseline), "--approved-by", "human:test",
             "--reason", "web fixture"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def _run_tacc(self, project: Path, baseline: Path, out_dir: Path, attempt: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
               "IDEAFLOW_BROWSER_DRIVER": str(STUB)}
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "run_t_acc.py"),
             "--workspace", str(project), "--spec", str(SPEC),
             "--out", str(out_dir / "attempts" / attempt / "acceptance_report.json"),
             "--baseline", str(baseline), "--attempt-id", attempt],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env)

    def test_offline_build_generates_run_checks_and_passes_tacc(self):
        result = self._build()
        self.assertEqual(result["status"], "passed", result["checks"]["problems"])
        self.assertEqual(result["manifest"]["stage"], "verified")
        project = Path(result["project"])
        for relative in ("main.py", "notes_backend.py", "web/index.html",
                         "web/app.js", "web/style.css", "tests/t_acc_cases.json"):
            self.assertTrue((project / relative).is_file(), relative)
        checks = result["checks"]["checks"]
        self.assertEqual(checks["status"], "passed")
        rows = {row["id"]: row for row in checks["checks"]}
        self.assertEqual(rows["ui-submit"]["type"], "browser")
        self.assertEqual(rows["ui-submit"]["status"], "passed")
        steps = [step["action"] for step in rows["ui-submit"]["evidence"]["steps"]]
        self.assertEqual(steps[:4], ["goto", "fill", "click", "expect_text"])
        self.assertEqual(rows["api-reject-empty"]["status_code"], 400)
        cases = _load(project / "tests" / "t_acc_cases.json")["cases"]
        executors = {row.get("executor", "cli") for row in cases}
        self.assertEqual(executors, {"cli", "http", "page", "browser"})
        self.assertTrue(all(row.get("source_hash") and row.get("source_ref") for row in cases))

        baseline = self.root / "baseline-v1.json"
        self._freeze(project, baseline)
        with self._env():
            completed = self._run_tacc(project, baseline, self.root / "tacc", "attempt-01")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        report = _load(self.root / "tacc" / "attempts" / "attempt-01" / "acceptance_report.json")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["coverage"]["executed_cases"], len(cases))
        web_evidence = self.root / "tacc" / "attempts" / "attempt-01" / "web" / "web_evidence.json"
        self.assertTrue(web_evidence.is_file())
        self.assertTrue((web_evidence.parent / "server.log").is_file())
        saved_shots = sorted((web_evidence.parent / "screenshots").glob("*.png"))
        self.assertGreaterEqual(len(saved_shots), 2)

    def test_broken_api_fails_with_evidence_and_auto_repair_passes_new_attempt(self):
        result = self._build("repair-out")
        project = Path(result["project"])
        baseline = self.root / "repair-out" / "baseline-v1.json"
        self._freeze(project, baseline)
        backend = project / "notes_backend.py"
        broken = backend.read_text(encoding="utf-8").replace(
            'return 200, {"items": list(NOTES)}', 'return 500, {"error": "broken"}')
        self.assertIn('"broken"', broken)
        backend.write_text(broken, encoding="utf-8", newline="\n")

        with self._env():
            completed = self._run_tacc(project, baseline, self.root / "broken-tacc", "attempt-01")
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        report_path = self.root / "broken-tacc" / "attempts" / "attempt-01" / "acceptance_report.json"
        report = _load(report_path)
        self.assertEqual(report["status"], "failed")
        failed_targets = {row["target"] for row in report["failures"]}
        self.assertIn("web/backend", failed_targets)

        scaffold = _load(project / "scaffold_contract.json")
        profile = _load(PROFILE)
        transcript = _load(TRANSCRIPT)
        with self._env():
            repaired = tacc_repair.repair_from_report(
                workspace=project, report_path=report_path, spec_path=SPEC,
                scaffold=scaffold, profile=profile,
                provider=lambda system, user, request_id=None: transcript["codegen:MOD-M-01"],
                max_rounds=1, evidence_dir=self.root / "repair-evidence",
                cases_path=project / "tests" / "t_acc_cases.json",
                baseline_path=baseline, rerun_tacc_gate=True)
        self.assertEqual(repaired["status"], "passed", repaired)
        tacc = repaired["bridge"]["tacc"]
        self.assertEqual(tacc["exit_code"], 0)
        self.assertEqual(tacc["status"], "passed")
        self.assertNotIn("attempt-01", tacc["report_path"])

    def test_broken_page_failure_locates_frontend_and_repairs_asset(self):
        result = self._build("frontend-out")
        project = Path(result["project"])
        baseline = self.root / "frontend-out" / "baseline-v1.json"
        self._freeze(project, baseline)
        html_path = project / "web" / "index.html"
        original = html_path.read_text(encoding="utf-8")
        html_path.write_text(original.replace('id="note-submit"', 'id="missing-submit"'),
                             encoding="utf-8", newline="\n")
        with self._env():
            completed = self._run_tacc(project, baseline, self.root / "frontend-tacc", "attempt-01")
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        report_path = self.root / "frontend-tacc" / "attempts" / "attempt-01" / "acceptance_report.json"
        report = _load(report_path)
        self.assertIn("web/frontend", {row["target"] for row in report["failures"]})
        transcript = _load(TRANSCRIPT)
        with self._env():
            repaired = tacc_repair.repair_from_report(
                workspace=project, report_path=report_path, spec_path=SPEC,
                scaffold=_load(project / "scaffold_contract.json"), profile=_load(PROFILE),
                provider=lambda system, user, request_id=None: transcript["codegen:MOD-M-02"],
                max_rounds=1, evidence_dir=self.root / "frontend-repair-evidence",
                cases_path=project / "tests" / "t_acc_cases.json",
                baseline_path=baseline, rerun_tacc_gate=True)
        self.assertEqual(repaired["status"], "passed", repaired)
        self.assertIn('id="note-submit"', html_path.read_text(encoding="utf-8"))

    def test_workbench_prepare_and_generate_use_web_adapter(self):
        spec = _load(SPEC)
        profile = _load(PROFILE)
        transcript = _load(TRANSCRIPT)

        def provider(system, user, request_id=None):
            if request_id == "profile":
                return profile
            if str(request_id) in transcript:
                return transcript[str(request_id)]
            raise AssertionError(f"unexpected provider call: {request_id}")

        root = self.root / "workbench"
        root.mkdir()
        build = workbench_tacc.prepare(root, spec, provider, use_paired=False)
        self.assertEqual(build["scaffold"]["app_type"], "web")
        spec_modules = {row["id"]: row for row in spec["modules"]}
        for module in build["scaffold"]["modules"]:
            task = build_project._task_for(module, spec_modules.get(module["module_id"][4:]))
            workbench_tacc.generate(root, spec, build, task, provider)
        manifest = _load(root / "app_manifest.json")
        self.assertEqual(manifest["app_type"], "web")
        self.assertIn("web_runtime", manifest)
        self.assertTrue((root / "main.py").is_file())
        self.assertTrue((root / "web" / "index.html").is_file())

    def test_web_profile_and_asset_contract_reject_bad_definitions(self):
        spec = _load(SPEC)
        profile = _load(PROFILE)
        scaffold = __import__("scaffold_contract").build_scaffold_contract(
            spec, package=profile["package"])
        adapter = project_adapters.WebAdapter()
        no_browser = json.loads(json.dumps(profile))
        no_browser["web"]["checks"] = [
            check for check in no_browser["web"]["checks"] if check["type"] != "browser"]
        no_browser["web"]["checks"].append({
            "id": "api-reject-boundary", "type": "http", "method": "POST",
            "path": "/api/notes", "json": {"content": ""}, "expect_status": 400,
            "expect_json_contains": {"error": "内容不能为空"},
            "acceptance_ids": ["ACC-01"], "category": "boundary",
        })
        with self.assertRaisesRegex(ValueError, "浏览器"):
            adapter.validate_contract(spec, no_browser, scaffold)
        missing_category = json.loads(json.dumps(profile))
        for check in missing_category["web"]["checks"]:
            if check.get("category") == "boundary":
                check["category"] = "normal"
        with self.assertRaisesRegex(ValueError, "未覆盖"):
            adapter.validate_contract(spec, missing_category, scaffold)

        workspace = self.root / "assets"
        workspace.mkdir()
        for relative, content in (
                ("web/index.html", '<!doctype html><html><body><form id="note-form">'
                                   '<input id="note-input"><ul id="note-list"></ul>'
                                   '<script src="/app.js"></script></form></body></html>'),
                ("web/app.js", "fetch('/api/wrong');\n"),
                ("web/style.css", "body {}\n")):
            path = workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        with self.assertRaisesRegex(web_project.WebProjectError, "WEB_SELECTOR_MISSING|WEB_API_NOT_WIRED"):
            web_project.validate_web_assets(workspace, profile, scaffold)


if __name__ == "__main__":
    unittest.main()
