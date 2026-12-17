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
        runtime.tasks = {"T1": {"task_id": "T1", "status": "done"}}
        runtime.delivery = {"delivery_id": "DLV-0001", "status": "draft", "items": []}
        runtime.delivery_checks = {
            "t_acc": {"status": "passed", "exit_code": 0},
            "final_review": {"status": "issues_found", "summary": "wrong behavior",
                             "counts": {"blocking": 1}},
        }
        gate = runtime.delivery_gate()
        self.assertFalse(gate["can_confirm"])
        self.assertTrue(any("最终语义评审未通过" in item for item in gate["reasons"]))


if __name__ == "__main__":
    unittest.main()
