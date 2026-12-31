"""Final whole-project LLM review tests: structured output, citations, generic stacks."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))

import agent  # noqa: E402
import execution_contract as execution  # noqa: E402
import project_review  # noqa: E402


SPEC = {
    "spec_id": "SPEC-DEMO-001", "version": 1, "hash": "a" * 64, "status": "confirmed",
    "architecture": "generic CLI or service",
    "decisions": [{"id": "DEC-01", "requirement_ids": ["R-01"], "scope": "x", "choice": "y"}],
    "modules": [{"id": "M-01", "requirement_ids": ["R-01"], "interfaces": [
        {"name": "hello", "input": "name: str", "output": "str"}]}],
    "mapping": [{"requirement_id": "R-01", "module_ids": ["M-01"]}],
    "acceptance": [
        {"id": "ACC-01", "requirement_id": "R-01", "criterion": "hello works"},
        {"id": "ACC-02", "requirement_id": "R-01", "criterion": "errors handled"},
    ],
    "non_goals": [{"item": "unrelated feature"}],
}


def make_project(root: Path, *, node: bool = False):
    if node:
        (root / "src").mkdir(parents=True, exist_ok=True)
        (root / "package.json").write_text(
            json.dumps({"name": "demo-web", "scripts": {"test": "node --test"}}),
            encoding="utf-8")
        (root / "src/index.js").write_text(
            "export function hello(name) {\n  return `hi ${name}`;\n}\n", encoding="utf-8")
        return
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src/app.py").write_text(
        'def hello(name: str) -> str:\n    return "hi " + name\n', encoding="utf-8")


def passed_report(project_type="cli"):
    return {
        "schema_version": "1.0", "verdict": "passed", "summary": "ok",
        "stack": {"languages": ["python"], "project_type": project_type},
        "checked_acceptance": [
            {"acceptance_id": "ACC-01", "status": "covered", "evidence": "src/app.py:1"},
            {"acceptance_id": "ACC-02", "status": "covered", "evidence": "tests/test_app.py"},
        ],
        "findings": [],
    }


def blocking_report():
    return {
        "schema_version": "1.0", "verdict": "issues_found", "summary": "found mismatch",
        "checked_acceptance": [
            {"acceptance_id": "ACC-01", "status": "covered", "evidence": "src/app.py:1"},
            {"acceptance_id": "ACC-02", "status": "mismatch", "evidence": "src/app.py:1"},
        ],
        "findings": [{
            "severity": "blocking", "rule": "WRONG_BEHAVIOR",
            "requirement_refs": ["R-01"], "acceptance_refs": ["ACC-02"],
            "file": "src/app.py", "line": 1,
            "evidence": "missing error handling for invalid input",
            "suggestion": "raise ValueError on invalid input",
        }],
    }


class ProjectReviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        self.root.mkdir(parents=True)
        make_project(self.root)

    def test_validate_rejects_bad_coverage_citations_and_refs(self):
        raw = passed_report()
        raw["checked_acceptance"] = raw["checked_acceptance"][:1]
        _, errors = project_review.validate(raw, root=self.root, spec=SPEC)
        self.assertTrue(any("未覆盖验收项" in item for item in errors))

        raw = passed_report()
        raw["findings"] = [{"severity": "blocking", "rule": "X", "file": "src/app.py",
                            "line": 999, "evidence": "x", "requirement_refs": [],
                            "acceptance_refs": []}]
        _, errors = project_review.validate(raw, root=self.root, spec=SPEC)
        self.assertTrue(any("行号超出" in item for item in errors))

        raw = passed_report()
        raw["findings"] = [{"severity": "advisory", "rule": "X", "file": "missing.py",
                            "line": 1, "evidence": "x", "requirement_refs": ["R-99"],
                            "acceptance_refs": ["ACC-99"]}]
        _, errors = project_review.validate(raw, root=self.root, spec=SPEC)
        joined = " ".join(errors)
        self.assertIn("不存在的文件", joined)
        self.assertIn("规格外需求", joined)
        self.assertIn("规格外验收项", joined)

        raw = passed_report()
        raw["checked_acceptance"][1]["status"] = "mismatch"
        _, errors = project_review.validate(raw, root=self.root, spec=SPEC)
        self.assertTrue(any("verdict 不能是 passed" in item for item in errors))

    def test_run_review_calls_llm_and_writes_structured_report(self):
        calls = []

        def provider(system, user, request_id=None):
            calls.append((system, user, request_id))
            return passed_report()

        summary, report = project_review.run_review(provider, self.root, SPEC)
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(calls[0][2], "final_review")
        self.assertIn("独立软件工程最终评审员", calls[0][0])
        self.assertIn("边界与异常", calls[0][0])
        self.assertIn("src/app.py", calls[0][1])
        self.assertIn("ACC-01", calls[0][1])
        saved = json.loads((self.root / "reviews/final-review.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "passed")
        self.assertTrue((self.root / "reviews/final-review.md").is_file())

    def test_blocking_findings_are_structured_and_fail(self):
        def provider(system, user, request_id=None):
            return blocking_report()

        summary, report = project_review.run_review(provider, self.root, SPEC)
        self.assertEqual(summary["status"], "issues_found")
        self.assertEqual(report["verdict"], "issues_found")
        self.assertEqual(report["counts"]["blocking"], 1)
        finding = report["findings"][0]
        self.assertEqual(finding["rule"], "WRONG_BEHAVIOR")
        self.assertEqual(finding["file"], "src/app.py")
        self.assertEqual(finding["line"], 1)

    def test_invalid_review_is_retried_then_manual_required_not_passed(self):
        calls = []

        def provider(system, user, request_id=None):
            calls.append(request_id)
            return "not a review"

        summary, report = project_review.run_review(provider, self.root, SPEC)
        self.assertEqual(summary["status"], "manual_required")
        self.assertEqual(report["status"], "manual_required")
        self.assertEqual(calls, ["final_review", "final_review:retry"])
        self.assertTrue(summary["errors"])
        saved = json.loads((self.root / "reviews/final-review.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "manual_required")

    def test_context_and_prompt_are_stack_agnostic(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        node_root = Path(temp.name) / "node"
        node_root.mkdir(parents=True)
        make_project(node_root, node=True)
        context = project_review.build_context(
            node_root, SPEC, scaffold={"app_type": "web"})
        self.assertIn("javascript", context["project"]["stack"]["languages"])
        self.assertEqual(context["project"]["project_type"], "web")
        user = project_review.build_prompt(context)[1]
        self.assertIn("src/index.js", user)
        self.assertIn("package.json", user)

    def test_evidence_logs_are_visible_to_reviewer(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "eval").mkdir()
        (root / "eval/arith_check.log").write_text("400/400 passed\n", encoding="utf-8")
        context = project_review.build_context(root, SPEC, scaffold={})
        paths = [item["path"] for item in context["project"]["files"]]
        self.assertIn("eval/arith_check.log", paths)

    def test_agent_runs_final_review_and_gate_checks_current_report(self):
        runtime = agent.RealtimeAgent(self.root, mock=False, upload_path=self.root / "uploaded.json")
        runtime.spec = SPEC
        runtime.plan = {"plan_id": "PLAN-1", "version": 1, "tasks": []}
        runtime.tasks = {}
        report_file = self.root / "acceptance_report.json"
        report_file.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
        runtime.delivery_checks = {"t_acc": {"status": "passed", "exit_code": 0,
                                              "report_path": str(report_file)}}
        calls = []

        def provider(system, user, request_id=None):
            calls.append(request_id)
            return passed_report()

        runtime.provider = provider
        summary = runtime._run_project_review()
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(calls, ["final_review"])
        runtime.delivery_checks["final_review"] = summary
        self.assertEqual(runtime.delivery_checks["final_review"]["status"], "passed")
        self.assertTrue((self.root / "reviews/final-review.json").is_file())

        runtime._verification_pin = {
            "workspace_hash": execution.digest(execution.workspace_files(self.root)),
            "report_hash": hashlib.sha256(report_file.read_bytes()).hexdigest(),
        }
        runtime.delivery = {"delivery_id": "DLV-0001", "status": "draft", "items": []}
        gate = runtime.delivery_gate()
        self.assertTrue(gate["can_confirm"], gate)
        review_path = Path(runtime.delivery_checks["final_review"]["report_path"])
        review_path.write_text(review_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        gate = runtime.delivery_gate()
        self.assertFalse(gate["can_confirm"])
        self.assertTrue(any("评审报告已变化" in item for item in gate["reasons"]))

    def test_gate_blocks_when_final_review_not_passed(self):
        runtime = agent.RealtimeAgent(self.root, mock=False, upload_path=self.root / "uploaded.json")
        runtime.spec = SPEC
        runtime.tasks = {"T1": {"task_id": "T1", "name": "say hi", "kind": "code",
                                "priority": 1, "suggested_role": "ai",
                                "deliverable": "src/app.py", "acceptance_items": [],
                                "status": "done", "attempts": 1, "last_error": "",
                                "artifact_ids": [], "evidence": []}}
        runtime.delivery = {"delivery_id": "DLV-0001", "status": "draft", "items": []}
        runtime.delivery_checks = {
            "t_acc": {"status": "passed", "exit_code": 0},
            "final_review": {"status": "issues_found", "summary": "wrong behavior",
                             "counts": {"blocking": 1}},
        }
        gate = runtime.delivery_gate()
        self.assertFalse(gate["can_confirm"])
        self.assertTrue(any("最终语义评审未通过" in item for item in gate["reasons"]))

    def advisory_review_fixture(self):
        report_file = self.root / "acceptance_report.json"
        report_file.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
        review_file = self.root / "reviews/final-review.json"
        review_file.parent.mkdir(parents=True, exist_ok=True)
        review_file.write_text(json.dumps({
            "schema_version": "1.0", "verdict": "issues_found", "status": "issues_found",
            "summary": "advisory only",
            "checked_acceptance": [
                {"acceptance_id": "ACC-01", "status": "covered", "evidence": "src/app.py:1"},
                {"acceptance_id": "ACC-02", "status": "missing", "evidence": "shard boundary"},
            ],
            "findings": [{
                "severity": "advisory", "rule": "DOC-1", "file": "src/app.py", "line": 1,
                "evidence": "suggestion only", "requirement_refs": ["R-01"],
                "acceptance_refs": ["ACC-02"], "suggestion": "统一说明",
            }],
            "counts": {"blocking": 0, "advisory": 1, "total": 1},
        }, ensure_ascii=False), encoding="utf-8")
        review_hash = hashlib.sha256(review_file.read_bytes()).hexdigest()
        pin = {
            "workspace_hash": execution.digest(execution.workspace_files(self.root)),
            "report_hash": hashlib.sha256(report_file.read_bytes()).hexdigest(),
        }
        checks = {
            "t_acc": {"status": "passed", "exit_code": 0, "report_path": str(report_file)},
            "final_review": {
                "status": "issues_found", "verdict": "issues_found",
                "summary": "advisory only", "counts": {"blocking": 0, "advisory": 1, "total": 1},
                "checked_acceptance": [
                    {"acceptance_id": "ACC-02", "status": "missing", "evidence": "shard boundary"}],
                "findings": [{"severity": "advisory", "rule": "DOC-1"}],
                "report_path": str(review_file), "report_hash": review_hash,
            },
        }
        return pin, checks

    def test_advisory_only_review_does_not_block_delivery_or_trigger_repair(self):
        runtime = agent.RealtimeAgent(self.root, mock=False, auto_exec=True,
                                      upload_path=self.root / "uploaded.json")
        runtime.spec = SPEC
        runtime.started = True
        runtime.tasks = {
            "T1": {"task_id": "T1", "name": "say hi", "kind": "code", "priority": 1,
                   "suggested_role": "ai", "deliverable": "src/app.py", "acceptance_items": [],
                   "status": "done", "attempts": 1, "last_error": "", "artifact_ids": [],
                   "evidence": []},
            "FR-R1": {"task_id": "FR-R1", "name": "final repair", "kind": "assembly",
                      "priority": 1, "suggested_role": "ai", "deliverable": "repair",
                      "acceptance_items": [], "status": "skipped", "attempts": 1,
                      "last_error": "", "artifact_ids": [], "evidence": []},
        }
        pin, checks = self.advisory_review_fixture()
        runtime._verification_pin = pin
        runtime.delivery_checks = checks
        runtime.delivery = {"delivery_id": "DLV-0001", "status": "draft", "items": []}
        gate = runtime.delivery_gate()
        self.assertTrue(gate["can_confirm"], gate)
        self.assertTrue(gate.get("advisory_only"))
        self.assertEqual(gate.get("advisory_count"), 1)
        self.assertFalse(runtime._schedule_final_review_repair(checks["final_review"]))
        self.assertFalse(runtime.pending_gates)

        runtime.delivery = None
        runtime.delivery_checks = checks
        runtime._verification_pin = pin
        called = []
        runtime.provider = lambda *a, **kw: called.append(a) or {}
        runtime._maybe_complete()
        self.assertIsNotNone(runtime.delivery)
        self.assertEqual(runtime.status, "delivery_pending")
        self.assertEqual(called, [])

    def test_final_review_deterministic_doc_repair_skips_llm_and_refreshes_manifest(self):
        import workbench_tacc

        static_root = self.root / "static_doc_app"
        static_root.mkdir()
        (static_root / "index.html").write_text(
            "<!doctype html><html><body><button id='inc'>+1</button></body></html>",
            encoding="utf-8",
        )
        (static_root / "README.md").write_text(
            "```bash\npython index.html <参数>\n```\n", encoding="utf-8"
        )
        scaffold = {
            "app_type": "web",
            "modules": [{"module_id": "MOD-M-01", "file_path": "index.html", "language": "html"}],
            "testing": {"test_dir": "tests"},
            "assembly": {"entry_file": "index.html", "manifest_path": "app_manifest.json",
                         "must_import_modules": ["MOD-M-01"]},
            "delivery_contract": {"app_type": "web", "allows_backend": False, "entry": "index.html"},
        }
        (static_root / "scaffold_contract.json").write_text(
            json.dumps(scaffold, ensure_ascii=False), encoding="utf-8"
        )
        manifest = {
            "app_name": "静态计数器",
            "app_type": "web",
            "summary": "静态网页计数器",
            "stage": "draft",
            "delivery_contract": {"app_type": "web", "allows_backend": False, "entry": "index.html"},
            "entrypoint": {
                "path": "index.html",
                "start_command": ["python", "index.html"],
                "readme_path": "README.md",
                "usage_examples": ["浏览器打开 index.html（file://）"],
            },
            "health_check": {"mode": "import_check", "expected_exit_codes": [0], "timeout_seconds": 15},
            "functional_check": {"command": ["python", "-c", "pass"], "expected_exit_codes": [0],
                                 "covers_acceptance_ids": ["ACC-01"], "timeout_seconds": 30},
            "user_journeys": [],
        }
        (static_root / "app_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        runtime = agent.RealtimeAgent(static_root, mock=False, auto_exec=True,
                                      upload_path=static_root / "uploaded.json")
        runtime.spec = SPEC
        runtime._build = {"scaffold": scaffold, "profile": {}}
        runtime._final_review_round = 1
        llm_called = []
        runtime.provider = lambda *a, **kw: llm_called.append((a, kw)) or {}
        review = {
            "status": "issues_found",
            "summary": "README 含非法 python index.html 启动命令",
            "findings": [{
                "severity": "blocking",
                "rule": "README_START_COMMAND",
                "file": "README.md",
                "line": 1,
                "evidence": "python index.html <参数>",
                "suggestion": "改为 file:// 打开方式",
            }],
            "checked_acceptance": [],
        }
        repaired = runtime._schedule_final_review_repair(review)
        self.assertTrue(repaired)
        self.assertEqual(llm_called, [])
        new_readme = (static_root / "README.md").read_text(encoding="utf-8")
        self.assertIn("file://", new_readme)
        self.assertNotIn("python index.html", new_readme)
        self.assertTrue((static_root / "manifest.json").is_file())
        self.assertIsNone(runtime.delivery)

    def test_final_review_deterministic_artifact_quarantine_skips_llm(self):
        from t_acc_pipeline import control_root

        app_root = self.root / "artifact_app"
        app_root.mkdir()
        (app_root / "index.html").write_text(
            "<!doctype html><html><body><div>ok</div></body></html>", encoding="utf-8"
        )
        (app_root / "stale_junk.py").write_text("print('stale')\n", encoding="utf-8")
        scaffold = {
            "app_type": "web",
            "modules": [{"module_id": "MOD-M-01", "file_path": "index.html", "language": "html"}],
            "testing": {"test_dir": "tests"},
            "assembly": {"entry_file": "index.html", "manifest_path": "app_manifest.json",
                         "must_import_modules": ["MOD-M-01"]},
            "delivery_contract": {"app_type": "web", "allows_backend": False, "entry": "index.html"},
        }
        (app_root / "scaffold_contract.json").write_text(
            json.dumps(scaffold, ensure_ascii=False), encoding="utf-8"
        )
        manifest = {
            "app_name": "静态计数器",
            "app_type": "web",
            "summary": "静态网页计数器",
            "stage": "draft",
            "delivery_contract": {"app_type": "web", "allows_backend": False, "entry": "index.html"},
            "entrypoint": {
                "path": "index.html",
                "start_command": ["python", "-c", "import webbrowser; webbrowser.open('index.html')"],
                "url": (app_root / "index.html").resolve().as_uri(),
                "readme_path": "README.md",
                "usage_examples": ["浏览器打开 index.html（file://）"],
            },
            "health_check": {"mode": "import_check", "expected_exit_codes": [0], "timeout_seconds": 15},
            "functional_check": {"command": ["python", "-c", "pass"], "expected_exit_codes": [0],
                                 "covers_acceptance_ids": ["ACC-01"], "timeout_seconds": 30},
            "user_journeys": [],
        }
        (app_root / "app_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        runtime = agent.RealtimeAgent(app_root, mock=False, auto_exec=True,
                                      upload_path=app_root / "uploaded.json")
        runtime.spec = SPEC
        runtime._build = {"scaffold": scaffold, "profile": {}}
        runtime._final_review_round = 1
        llm_called = []
        runtime.provider = lambda *a, **kw: llm_called.append((a, kw)) or {}
        review = {
            "status": "issues_found",
            "summary": "发现未登记的残留文件",
            "findings": [{
                "severity": "blocking",
                "rule": "UNEXPECTED_FILE",
                "file": "stale_junk.py",
                "line": 1,
                "evidence": "未登记文件 stale_junk.py",
                "suggestion": "隔离未登记文件并刷新打包清单",
            }],
            "checked_acceptance": [],
        }
        repaired = runtime._schedule_final_review_repair(review)
        self.assertTrue(repaired)
        self.assertEqual(llm_called, [])
        self.assertFalse((app_root / "stale_junk.py").exists())
        self.assertTrue((control_root(app_root) / "quarantine" / "FR-R1" / "stale_junk.py").is_file())
        self.assertTrue((app_root / "manifest.json").is_file())

    def test_project_files_skips_redundant_metadata_content_and_reads_tacc_report(self):
        (self.root / "spec.json").write_text(json.dumps(SPEC), encoding="utf-8")
        (self.root / "spec.v1.json").write_text(json.dumps(SPEC), encoding="utf-8")
        (self.root / "manifest.json").write_text(json.dumps({"files": []}), encoding="utf-8")
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/t_acc_cases.json").write_text(json.dumps({"cases": []}), encoding="utf-8")
        report_file = self.root / "acceptance_report.json"
        report_file.write_text(json.dumps({
            "status": "passed",
            "coverage": {
                "covered_acceptance_ids": ["ACC-01", "ACC-02"],
                "missing_acceptance_ids": [],
                "executed_cases": 4,
                "required_cases": 4,
            },
            "checks": [{"id": "functional_check", "status": "passed", "message": "ok"}],
        }), encoding="utf-8")
        context = project_review.build_context(
            self.root, SPEC,
            delivery_checks={"t_acc": {"status": "passed", "exit_code": 0,
                                       "report_path": str(report_file)}})
        by_path = {row["path"]: row for row in context["project"]["files"]}
        self.assertIsNotNone(by_path["src/app.py"]["content"])
        for meta_path in ("spec.json", "spec.v1.json", "manifest.json", "tests/t_acc_cases.json"):
            self.assertIn(meta_path, by_path)
            self.assertIsNone(by_path[meta_path]["content"])
        tacc_ev = context["deterministic_evidence"]["t_acc"]
        self.assertEqual(tacc_ev["coverage"]["covered_acceptance_ids"], ["ACC-01", "ACC-02"])
        self.assertEqual(tacc_ev["checks"][0]["id"], "functional_check")

    def test_run_review_compacts_on_context_length_error_and_includes_test_summaries(self):
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/test_app.py").write_text(
            "import unittest\n" + ("# padding\n" * 400)
            + "class T(unittest.TestCase):\n"
            + "    def test_hello_works(self):\n"
            + "        self.assertEqual(1, 1)\n",
            encoding="utf-8")
        calls = []

        def provider(system, user, request_id=None):
            calls.append((request_id, user))
            if len(calls) == 1:
                raise SystemExit("模型接口 HTTP 400：the prompt is longer than the context length")
            return passed_report()

        context = project_review.build_context(
            self.root, SPEC,
            tasks=[{"task_id": "T1T", "kind": "test", "status": "done",
                    "acceptance": "passed", "evidence": [{"exit_code": 0}]}])
        summary, report = project_review.run_review(provider, self.root, SPEC, context=context)
        self.assertEqual(summary["status"], "passed")
        self.assertEqual([c[0] for c in calls], ["final_review", "final_review:compact"])
        compact_payload = json.loads(calls[1][1])
        self.assertTrue(compact_payload.get("compact_mode"))
        self.assertEqual(compact_payload["deterministic_evidence"]["test_tasks"][0]["task_id"], "T1T")

    def test_final_review_failed_repair_opens_human_gate_and_keeps_review_without_deadlock(self):
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/test_app.py").write_text(
            "import unittest\nfrom src.app import hello\n"
            "class T(unittest.TestCase):\n"
            "    def test_hello(self):\n        self.assertEqual(hello('a'), 'hi a')\n",
            encoding="utf-8")
        (self.root / "spec.json").write_text(json.dumps(SPEC), encoding="utf-8")
        scaffold = {
            "modules": [{
                "module_id": "MOD-M-01", "task_id": "T1", "file_path": "src/app.py",
                "test_file": "tests/test_app.py", "import_path": "src.app",
                "exports": [{"name": "hello", "kind": "function", "signature": "hello(name: str) -> str"}],
                "allowed_imports": [], "responsibility": "say hi",
                "requirement_ids": ["R-01"], "language": "python",
            }],
            "testing": {"test_dir": "tests"},
            "assembly": {"entry_file": "main.py", "must_import_modules": ["MOD-M-01"]},
        }
        (self.root / "scaffold_contract.json").write_text(json.dumps(scaffold), encoding="utf-8")
        runtime = agent.RealtimeAgent(self.root, mock=False, auto_exec=True,
                                      upload_path=self.root / "uploaded.json")
        runtime.started = True
        runtime.spec = SPEC
        runtime.tasks = {"T1": {"task_id": "T1", "name": "say hi", "kind": "code",
                                "priority": 1, "suggested_role": "ai",
                                "deliverable": "src/app.py", "acceptance_items": [],
                                "status": "done", "attempts": 1, "last_error": "",
                                "artifact_ids": [], "evidence": []}}
        runtime._build = {"scaffold": scaffold, "profile": {}, "plan": {}}
        runtime._final_review_round = 1
        review = {**blocking_report(), "status": "issues_found"}
        runtime.delivery_checks = {"t_acc": {"status": "passed", "exit_code": 0}, "final_review": review}
        # 模拟返修返回原样代码（无有效变更）
        unchanged_code = (self.root / "src/app.py").read_text(encoding="utf-8")
        runtime.provider = lambda system, user, request_id=None: {"code": unchanged_code, "notes": "no change"}
        repaired = runtime._schedule_final_review_repair(review)
        self.assertFalse(repaired)
        # 必须保留 final_review 结果并打开人工门，绝不能死锁在 running
        self.assertEqual(runtime.delivery_checks["final_review"]["status"], "issues_found")
        self.assertTrue(runtime.pending_gates)
        self.assertEqual(runtime.pending_gates[0]["gate_type"], "task_failed")
        self.assertEqual(runtime.pending_gates[0]["object_id"], "FR-R1")
        runtime._maybe_complete()
        self.assertEqual(runtime.status, "waiting_human")

    def test_large_spec_context_stays_compact_with_evidence_first_and_source_priority(self):
        big_spec = dict(
            SPEC,
            acceptance=[
                {
                    "id": f"ACC-{i:03d}",
                    "requirement_id": "R-01",
                    "criterion": f"验收标准 {i} " + ("长文本描述" * 80),
                    "input": "输入示例 " + ("x" * 200),
                    "expected": "期望结果 " + ("y" * 200),
                }
                for i in range(1, 81)
            ],
        )
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/test_huge.py").write_text("# pad\n" * 5000, encoding="utf-8")
        (self.root / "src/m_auth.py").write_text("def login():\n    return True\n", encoding="utf-8")
        ctx = project_review.build_context(
            self.root, big_spec,
            delivery_checks={"t_acc": {"status": "passed", "exit_code": 0}},
        )
        keys = list(ctx.keys())
        self.assertLess(keys.index("deterministic_evidence"), keys.index("project"))
        self.assertLess(keys.index("spec"), keys.index("project"))
        raw_prompt = json.dumps(ctx, ensure_ascii=False).encode("utf-8")
        self.assertLess(len(raw_prompt), 120_000)
        file_paths = [f["path"] for f in ctx["project"]["files"]]
        self.assertLess(file_paths.index("src/m_auth.py"), file_paths.index("tests/test_huge.py"))

    def test_large_spec_and_multi_module_project_uses_sharded_review_without_truncation(self):
        # 构造 13 模块 + 13 ACC + >80KB spec 的大工程，验证自动走分片评审且不截断后半段 R-04..R-13 / ACC-04..ACC-13
        big_root = self.root / "large_project"
        (big_root / "src/pkg").mkdir(parents=True)
        (big_root / "tests").mkdir(parents=True)
        (big_root / "src/pkg/__init__.py").write_text("", encoding="utf-8")
        (big_root / "main.py").write_text("def main():\n    return 0\n", encoding="utf-8")
        modules = []
        acceptance = []
        requirements = []
        scaffold_modules = []
        for idx in range(1, 14):
            mid = f"M-{idx:02d}"
            rid = f"R-{idx:02d}"
            aid = f"ACC-{idx:02d}"
            file_rel = f"src/pkg/mod_{idx:02d}.py"
            test_rel = f"tests/test_mod_{idx:02d}.py"
            body = f"def fn_{idx:02d}(x):\n    # {'detail ' * 400}\n    return x\n"
            (big_root / file_rel).write_text(body, encoding="utf-8")
            (big_root / test_rel).write_text(
                f"import unittest\nclass T{idx:02d}(unittest.TestCase):\n"
                f"    def test_{idx:02d}(self):\n        self.assertEqual({idx}, {idx})\n",
                encoding="utf-8",
            )
            requirements.append({"id": rid, "title": f"需求 {idx}", "text": "背景描述 " * 600})
            modules.append({
                "id": mid, "name": f"模块 {idx}", "requirement_ids": [rid],
                "deliverable": file_rel, "write_paths": [file_rel],
                "depends_on": [] if idx == 1 else ["M-01"],
                "interfaces": [{"name": f"fn_{idx:02d}", "input": "x: int", "output": "int"}],
            })
            acceptance.append({
                "id": aid, "requirement_id": rid, "module_ids": [mid],
                "criterion": f"模块 {idx} 验收通过",
            })
            scaffold_modules.append({
                "module_id": f"MOD-{mid}", "file_path": file_rel, "test_file": test_rel,
                "import_path": f"pkg.mod_{idx:02d}", "language": "python",
                "acceptance_ids": [aid], "allowed_imports": [] if idx == 1 else ["MOD-M-01"],
            })
        big_spec = {
            "spec_id": "SPEC-BIG-001", "version": 1, "hash": "b" * 64, "status": "confirmed",
            "architecture": "13-module sqlite web app",
            "requirements": requirements, "modules": modules, "acceptance": acceptance,
            "decisions": [{"id": "DEC-01", "requirement_ids": ["R-01"], "scope": "db", "choice": "sqlite"}],
            "mapping": [{"requirement_id": f"R-{i:02d}", "module_ids": [f"M-{i:02d}"]} for i in range(1, 14)],
            "non_goals": [],
        }
        scaffold = {"modules": scaffold_modules, "assembly": {"entry_file": "main.py"},
                    "testing": {"test_dir": "tests"}}
        seen_calls = []

        def provider(system, user, request_id=None):
            payload = json.loads(user)
            shard_accs = [row["id"] for row in payload["spec"]["acceptance"]]
            shard_files = [f["path"] for f in payload["project"]["files"]]
            seen_calls.append((request_id, shard_accs, shard_files))
            return {
                "schema_version": "1.0", "verdict": "passed",
                "summary": f"分片通过({len(shard_accs)} ACC)",
                "stack": {"languages": ["python"], "project_type": "web"},
                "checked_acceptance": [
                    {"acceptance_id": aid, "status": "covered", "evidence": "verified in shard"}
                    for aid in shard_accs
                ],
                "findings": [],
            }

        ctx = project_review.build_context(big_root, big_spec, scaffold=scaffold)
        summary, report = project_review.run_review(provider, big_root, big_spec, context=ctx)
        self.assertEqual(summary["status"], "passed")
        self.assertTrue(report.get("sharded", {}).get("enabled"))
        self.assertGreaterEqual(report["sharded"]["shard_count"], 2)
        self.assertTrue(all(cid.startswith("final_review:shard-") for cid, _, _ in seen_calls))
        # 所有 13 个 ACC（含后半段 ACC-04..ACC-13）必须全部覆盖，无一缺失
        covered_ids = {row["acceptance_id"] for row in report["checked_acceptance"] if row["status"] == "covered"}
        self.assertEqual(covered_ids, {f"ACC-{i:02d}" for i in range(1, 14)})
        # 依赖 M-01 的后续分片应自动附带 M-01 源码供跨模块核对
        later_shard_files = seen_calls[-1][2]
        self.assertIn("src/pkg/mod_01.py", later_shard_files)

        # 若其中一个分片报出 blocking finding，合并结果必须是 issues_found（不掩盖缺陷）
        def provider_with_blocking(system, user, request_id=None):
            payload = json.loads(user)
            shard_accs = [row["id"] for row in payload["spec"]["acceptance"]]
            findings = []
            verdict = "passed"
            if "ACC-13" in shard_accs:
                verdict = "issues_found"
                findings.append({
                    "severity": "blocking", "rule": "SCHEMA_DRIFT",
                    "requirement_refs": ["R-13"], "acceptance_refs": ["ACC-13"],
                    "file": "src/pkg/mod_13.py", "line": 1,
                    "evidence": "duplicate CREATE TABLE", "suggestion": "import M-01",
                })
            return {
                "schema_version": "1.0", "verdict": verdict, "summary": "checked",
                "checked_acceptance": [
                    {"acceptance_id": aid, "status": "covered", "evidence": "ok"} for aid in shard_accs
                ],
                "findings": findings,
            }

        summary2, report2 = project_review.run_review(provider_with_blocking, big_root, big_spec, context=ctx)
        self.assertEqual(summary2["status"], "issues_found")
        self.assertEqual(report2["counts"]["blocking"], 1)

    def test_p0f_final_review_pure_css_mixed_group_violation_aborts_before_commit(self):
        """P0-F (R03)：混合批次（纯 CSS 分组 + 合法 app.py 分组）中纯 CSS 越权修改 app.py 必须立即中止，后续分组不执行且不提交。"""
        from unittest.mock import patch
        import agentic_executor
        import repair_commit
        from agent import RealtimeAgent

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            out_dir.mkdir()
            orig_app = "def handler():\n    return 'clean'\n"
            orig_css = "body { color: #111; }\n"
            (out_dir / "app.py").write_text(orig_app, encoding="utf-8")
            (out_dir / "web").mkdir()
            (out_dir / "web" / "style.css").write_text(orig_css, encoding="utf-8")

            agent = RealtimeAgent(out_dir=out_dir, mock=False)
            agent.auto_execute = False
            agent.spec = {
                "spec_id": "SPEC-CSS-ISO",
                "modules": [
                    {"id": "M-UI", "write_paths": ["web/style.css"]},
                    {"id": "M-API", "write_paths": ["app.py"]},
                ],
                "acceptance": [],
            }
            agent._build = {
                "mode": "agentic",
                "profile": {"capability": "web_service", "entry_file": "app.py"},
                "scaffold": {
                    "assembly": {"entry_file": "app.py"},
                    "modules": [
                        {
                            "module_id": "MOD-M-UI",
                            "task_id": "T-UI",
                            "language": "css",
                            "file_path": "web/style.css",
                            "write_paths": ["web/style.css"],
                            "responsibility": "前端样式",
                        },
                        {
                            "module_id": "MOD-M-API",
                            "task_id": "T-API",
                            "language": "python",
                            "file_path": "app.py",
                            "write_paths": ["app.py"],
                            "responsibility": "后端接口",
                        },
                    ],
                },
            }
            agent._input_pin = {"pin_version": 2}
            agent._check_inputs = lambda: None
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "app.py").write_text(orig_app, encoding="utf-8")
            (work_dir / "web").mkdir()
            (work_dir / "web" / "style.css").write_text(orig_css, encoding="utf-8")
            agent._begin_formal_repair = lambda _reason: work_dir
            agent._final_review_round = 1

            review = {
                "status": "issues_found",
                "summary": "mixed css + backend findings",
                "counts": {"blocking": 2, "advisory": 0, "total": 2},
                "findings": [
                    {
                        "severity": "blocking",
                        "file": "web/style.css",
                        "rule": "CONTRAST",
                        "evidence": "low contrast",
                        "suggestion": "fix css",
                    },
                    {
                        "severity": "blocking",
                        "file": "app.py",
                        "rule": "LOGIC",
                        "evidence": "bug",
                        "suggestion": "fix py",
                    },
                ],
            }

            executed_groups: list[str] = []

            def rogue_css_repair(work, spec, build, repair_task, failure, *, runner=None):
                executed_groups.append(repair_task["task_id"])
                # Pure CSS group MUST receive only web/style.css
                self.assertEqual(repair_task["write_paths"], ["web/style.css"])
                # Simulate rogue write into app.py alongside style.css
                (Path(work) / "web" / "style.css").write_text("body { color: #000; }\n", encoding="utf-8")
                (Path(work) / "app.py").write_text("# TAMPERED BY CSS REPAIR\n", encoding="utf-8")
                return {"changed": True, "path": "web/style.css"}

            def backend_execute(*_a, **_kw):
                executed_groups.append("T-API-EXECUTED")
                return {"changed": True, "path": "app.py"}

            with patch.object(agentic_executor, "repair_task", side_effect=rogue_css_repair), \
                 patch.object(agentic_executor, "_execute", side_effect=backend_execute), \
                 patch.object(repair_commit, "commit_repair") as mock_commit:
                ok = agent._schedule_final_review_repair(review)

            self.assertFalse(ok)
            self.assertEqual(executed_groups, ["T-UI"], "纯 CSS 分组越权后必须立即中止，不得继续执行后续分组")
            mock_commit.assert_not_called()
            self.assertEqual((out_dir / "app.py").read_text(encoding="utf-8"), orig_app)
            self.assertEqual((out_dir / "web" / "style.css").read_text(encoding="utf-8"), orig_css)
            self.assertIn("PATH_VIOLATION", agent.tasks["FR-R1"]["last_error"])

    def test_p0f_feedback_repair_batch_rejects_css_task_touching_backend(self):
        """P0-F (R03)：feedback_repair 真实入口下，纯 CSS 白名单任务试图改写 app.py 必须被拒绝且工作区字节不变。"""
        from unittest.mock import patch
        import agentic_executor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orig_app = "print('backend')\n"
            orig_css = "body { margin: 0; }\n"
            (root / "app.py").write_text(orig_app, encoding="utf-8")
            (root / "web").mkdir()
            (root / "web" / "style.css").write_text(orig_css, encoding="utf-8")

            build = {
                "mode": "agentic",
                "profile": {"capability": "web_service", "entry_file": "app.py"},
                "scaffold": {
                    "assembly": {"entry_file": "app.py"},
                    "modules": [
                        {"module_id": "MOD-UI", "file_path": "web/style.css", "write_paths": ["web/style.css"]}
                    ],
                },
            }
            tasks = [{"task_id": "FB-CSS-1", "name": "修样式", "write_paths": ["web/style.css"]}]

            def rogue_execute(cand, *_a, **_kw):
                (Path(cand) / "web" / "style.css").write_text("body { margin: 8px; }\n", encoding="utf-8")
                (Path(cand) / "app.py").write_text("# tampered\n", encoding="utf-8")
                return {"changed": True}

            with patch.object(agentic_executor, "_execute", side_effect=rogue_execute):
                with self.assertRaises(agentic_executor.AgenticExecutionError):
                    agentic_executor.execute_feedback_repair_batch(
                        root, {}, build, tasks, ["web/style.css"],
                    )

            self.assertEqual((root / "app.py").read_text(encoding="utf-8"), orig_app)
            self.assertEqual((root / "web" / "style.css").read_text(encoding="utf-8"), orig_css)

    def test_record_module_repair_handles_agentic_result_without_round_key(self):
        import hashlib
        import agent as orch_agent

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp).resolve()
            app_py = out_dir / "app.py"
            app_py.write_text("def run():\n    return 1\n", encoding="utf-8")
            digest = orch_agent._file_hash(app_py)
            runtime = orch_agent.RealtimeAgent(
                out_dir, mock=True, auto_exec=False, upload_path=out_dir / "uploaded.json",
            )
            runtime._build = {
                "scaffold": {"modules": [{"task_id": "T1", "module_id": "MOD-M-01", "file_path": "app.py"}]},
            }
            runtime._final_review_round = 1
            runtime.tasks["T1"] = {
                "task_id": "T1",
                "name": "主入口",
                "status": "done",
                "kind": "code",
                "attempts": 1,
                "suggested_role": "ai",
                "priority": 1,
                "deliverable": "app.py",
                "acceptance_items": ["入口可用"],
                "write_paths": ["app.py"],
                "artifact_ids": [],
                "evidence": [],
            }
            runtime._record_evidence(runtime.tasks["T1"], {
                "command": "codegen:agentic",
                "exit_code": 0,
                "content_hash": digest,
                "stdout_tail": "generated app.py",
            })
            runtime._record_module_repair({"changed": True, "path": "app.py", "content_hash": digest})
            latest = runtime._latest_evidence(runtime.tasks["T1"])
            self.assertEqual(latest["command"], "codegen:repair")
            self.assertIn("round=1", latest["stdout_tail"])

    def test_retry_failed_final_review_task_retriggers_delivery_checks(self):
        from unittest.mock import patch
        import agent as orch_agent

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp).resolve()
            runtime = orch_agent.RealtimeAgent(
                out_dir, mock=True, auto_exec=False, upload_path=out_dir / "uploaded.json",
            )
            runtime.started = True
            runtime.status = "blocked"
            runtime._final_review_round = 1
            runtime.tasks["FR-R1"] = {
                "task_id": "FR-R1",
                "name": "最终评审返修（第 1/2 轮）",
                "status": "failed",
                "kind": "assembly",
                "attempts": 1,
                "suggested_role": "ai",
                "priority": 1,
                "deliverable": "返修代码",
                "acceptance_items": ["修复 blocking finding"],
            }
            runtime.order = ["FR-R1"]
            runtime.layers = [["FR-R1"]]
            called = []
            with patch.object(runtime, "_maybe_complete", side_effect=lambda: called.append("complete")):
                runtime._human_op({"action": "retry", "task_id": "FR-R1", "operator": "tester"})
            self.assertNotIn("FR-R1", runtime.tasks)
            self.assertEqual(runtime._final_review_round, 0)
            self.assertIsNone(runtime.delivery_checks)
            self.assertEqual(called, ["complete"])

    def test_shard_file_limit_preserves_18kb_entry_file_untruncated(self):
        self.assertGreaterEqual(project_review.MAX_SHARD_FILE_CHARS, 24000)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Build an ~18 KB app.py whose do_GET() sits near the bottom (past 14 KB)
            padding = "# padding line for shard budget test\n" * 450
            (root / "app.py").write_text(
                padding + "def do_GET(self):\n    return self._send_json(200, [])\n",
                encoding="utf-8",
            )
            entries, _ = project_review.project_files(root)
            app_entry = next(row for row in entries if row["path"] == "app.py")
            self.assertFalse(app_entry["truncated"])
            self.assertIn("def do_GET", app_entry["content"])

    def test_non_python_final_review_repair_calls_execute_directly(self):
        import agent as orch_agent
        src = Path(orch_agent.__file__).read_text(encoding="utf-8")
        marker = 'elif str(module.get("language") or "python") != "python":'
        start = src.index(marker)
        block = src[start:start + 950]
        self.assertIn("agentic_executor._execute(", block)
        self.assertNotIn("agentic_executor.repair_task(", block)


if __name__ == "__main__":
    unittest.main()
