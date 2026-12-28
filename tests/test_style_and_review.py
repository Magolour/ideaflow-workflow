"""Style gate and deterministic structured review node tests."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))

import agent  # noqa: E402
import codegen  # noqa: E402
import repair  # noqa: E402
import review_gate  # noqa: E402
import style_gate  # noqa: E402
import testgen  # noqa: E402
import workbench_tacc  # noqa: E402

CLEAN_MODULE = 'def hello(name: str) -> str:\n    return "hi " + name\n'
CLEAN_TEST = (
    "import unittest\n\n"
    "from app.greeter import hello\n\n\n"
    "class GreeterTest(unittest.TestCase):\n"
    "    def test_hello(self):\n"
    '        self.assertEqual(hello("a"), "hi a")\n'
)


def greeter_setup():
    module = {
        "module_id": "MOD-A",
        "task_id": "T1",
        "file_path": "src/app/greeter.py",
        "test_file": "tests/test_greeter.py",
        "import_path": "app.greeter",
        "responsibility": "greeting",
        "exports": [{"name": "hello", "kind": "function",
                     "signature": "hello(name: str) -> str", "description": "greet"}],
        "allowed_imports": [],
    }
    scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                "shared_exceptions": [], "assembly": {"entry_file": "main.py"}}
    task = {"task_id": "T1", "name": "greeter", "deliverable": "src/app/greeter.py",
            "acceptance_items": ["hello works"], "write_paths": ["src/app/greeter.py"],
            "design_refs": ["M-01"]}
    return module, scaffold, task


class StyleGateTest(unittest.TestCase):
    def test_structured_style_issues(self):
        issues = style_gate.check_source(
            "import os, sys\n\ndef bad():\n\treturn 1 == True  \n", "x.py")
        rules = {row["rule"] for row in issues}
        self.assertTrue({"STYLE-E401", "STYLE-W191", "STYLE-W291", "STYLE-E712"} <= rules)
        for row in issues:
            self.assertEqual(row["file"], "x.py")
            self.assertIsInstance(row["line"], int)
            self.assertIsInstance(row["column"], int)
        self.assertEqual([], style_gate.check_source(CLEAN_MODULE, "x.py"))

    def test_prompts_include_style_rules(self):
        for prompt in (codegen.SYSTEM_PROMPT, codegen.PAIR_SYSTEM_PROMPT, repair.SYSTEM_PROMPT):
            self.assertIn("PEP 8", prompt)
            self.assertIn("STYLE-E501", prompt)
            self.assertIn("100", prompt)

    def test_codegen_repairs_style_issue_and_fails_after_retry(self):
        module, scaffold, task = greeter_setup()
        replies = [
            {"code": 'def hello(name: str) -> str:\n    value = "hi " + name  \n    return value\n',
             "notes": "bad"},
            {"code": CLEAN_MODULE, "notes": "fixed"},
        ]
        calls = []

        def chat(system, user):
            calls.append((system, user))
            return replies[len(calls) - 1]

        with tempfile.TemporaryDirectory() as tmp:
            result = codegen.generate_scaffolded(task, tmp, chat, module, scaffold,
                                                 require_test=False, write_test=False)
            self.assertEqual(result["path"], "src/app/greeter.py")
            self.assertEqual((Path(tmp) / "src/app/greeter.py").read_text(encoding="utf-8"),
                             CLEAN_MODULE)
        self.assertEqual(len(calls), 2)
        self.assertIn("STYLE-W291", calls[1][1])

        def always_bad(system, user):
            return {"code": 'def hello(name: str) -> str:\n    value = "x"  \n    return value\n',
                    "notes": "bad"}

        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(
                codegen.CodegenError, "STYLE_VIOLATION|STYLE-W291"):
            codegen.generate_scaffolded(task, tmp, always_bad, module, scaffold,
                                        require_test=False, write_test=False)

    def test_repair_retries_style_then_succeeds(self):
        module, scaffold, _ = greeter_setup()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/app").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "src/app/greeter.py").write_text(
                'def hello(name: str) -> str:\n    return "old"\n', encoding="utf-8")
            (root / "tests/test_greeter.py").write_text(CLEAN_TEST, encoding="utf-8")
            calls = []

            def chat(system, user):
                calls.append((system, user))
                if len(calls) == 1:
                    return {"code": 'def hello(name: str) -> str:\n    value = "new"  \n    return value\n'}
                return {"code": CLEAN_MODULE, "notes": "fixed"}

            result = repair.apply_module_repair(root, module, scaffold, {"summary": "style"},
                                                chat, round_no=1)
            self.assertTrue(result["changed"])
            self.assertEqual((root / "src/app/greeter.py").read_text(encoding="utf-8"),
                             CLEAN_MODULE)
            self.assertEqual(len(calls), 2)
            self.assertIn("STYLE-W291", calls[1][1])
            self.assertIn("PEP 8", calls[0][0])


class ReviewGateTest(unittest.TestCase):
    def test_test_revision_guard_rejects_removal_skip_and_weakening(self):
        module, scaffold, _ = greeter_setup()
        original = CLEAN_TEST
        good = original.replace('"hi a"', '"hi other"')
        review_gate.validate_test_revision_edit(
            original.encode(), good.encode(), module, scaffold)
        for bad, reason in [
            (original.replace('        self.assertEqual(hello("a"), "hi a")\n',
                              '        pass\n'),
             "TEST_ASSERT_REMOVED"),
            (original.replace("    def test_hello(self):",
                              "    @unittest.skip('x')\n    def test_hello(self):"),
             "TEST_SKIP_ADDED"),
            (original.replace("self.assertEqual(hello(\"a\"), \"hi a\")",
                              "self.assertTrue(True)"), "TEST_ASSERT_WEAKENED"),
            (original.replace("hello(\"a\")", "\"hi a\""), "TEST_ACTUAL_CHANGED"),
        ]:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    review_gate.validate_test_revision_edit(
                        original.encode(), bad.encode(), module, scaffold)

    def test_shared_acceptance_module_import_allowed_in_tests(self):
        module, scaffold, _ = greeter_setup()
        module["acceptance_ids"] = ["ACC-01"]
        scaffold["modules"].append({
            "module_id": "MOD-B", "import_path": "app.enroll", "allowed_imports": [],
            "acceptance_ids": ["ACC-01"]})
        source = ("import unittest\nimport app.greeter as g\nimport app.enroll\n\n"
                  "class T(unittest.TestCase):\n"
                  "    def test_one(self): self.assertEqual(g.hello('a'), 'hi a')\n")
        problems = review_gate._test_quality(source, module, scaffold)
        self.assertFalse(any("app.enroll" in row for row in problems), problems)

    def test_domain_param_provider_import_allowed_in_tests(self):
        module, scaffold, _ = greeter_setup()
        module["exports"] = [{
            "name": "hello",
            "params": [{"name": "actor", "type": "Actor"}],
            "returns": {"type": "dict"},
        }]
        scaffold["modules"].extend([
            {"module_id": "MOD-AUTH", "import_path": "auth", "allowed_imports": [],
             "exports": [{"name": "require_actor", "returns": {"type": "Actor"}}]},
            {"module_id": "MOD-OTHER", "import_path": "other", "allowed_imports": [],
             "exports": [{"name": "run", "returns": {"type": "dict"}}]},
        ])
        good = ("import unittest\nimport auth\nimport app.greeter as g\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_one(self): self.assertEqual(g.hello('a'), 'hi a')\n")
        self.assertEqual([], review_gate._test_quality(good, module, scaffold))
        bad = good.replace("import auth", "import other")
        self.assertTrue(any("other" in row for row in review_gate._test_quality(bad, module, scaffold)))

    def test_expectation_edit_guard_only_allows_expected_changes(self):
        module, scaffold, _ = greeter_setup()
        original = CLEAN_TEST
        good = original.replace('"hi a"', '"hi other"')
        review_gate.validate_test_expectation_edit(
            original.encode(), good.encode(), module, scaffold)
        for bad, reason in [
            (original.replace('self.assertEqual(hello("a"), "hi a")', 'pass'), "TEST_ASSERT_REMOVED"),
            (original.replace('hello("a")', '"hi a"'), "TEST_ACTUAL_CHANGED"),
            (original.replace('    def test_hello(self):',
                              '    @unittest.skip("x")\n    def test_hello(self):'),
             "TEST_SKIP_ADDED"),
        ]:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    review_gate.validate_test_expectation_edit(
                        original.encode(), bad.encode(), module, scaffold)

    def test_package_imports_respect_direct_scaffold_dependencies(self):
        module, scaffold, _ = greeter_setup()
        module["allowed_imports"] = ["MOD-B"]
        scaffold["modules"].extend([
            {"module_id": "MOD-B", "import_path": "app.store", "allowed_imports": ["MOD-C"]},
            {"module_id": "MOD-C", "import_path": "app.grading"},
        ])
        self.module = module
        for statement, forbidden in [
            ("from app import greeter as g, store", ""),
            ("from app.store import load", ""),
            ("import app.greeter as g\nimport app.store", ""),
            ("from app import greeter, store, grading as other", "app.grading"),
            ("from app.grading import score", "app.grading"),
            ("import app.grading as other", "app.grading"),
            ("import app.store.extra", "app.store.extra"),
        ]:
            with self.subTest(statement=statement):
                self.test_source = statement + "\n" + CLEAN_TEST
                self.write_files(CLEAN_MODULE)
                report = review_gate.review_module(self.root, module, scaffold, run_tests=False)
                if forbidden:
                    self.assertEqual(report["status"], "failed")
                    self.assertTrue(any(row["rule"] == "TEST-QUALITY"
                                        and forbidden in row["message"] for row in report["issues"]))
                else:
                    self.assertEqual(report["status"], "passed", report["issues"])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "project"
        self.root.mkdir(parents=True)
        spec = json.loads((ROOT / "cases/specs/wordcount.spec.json").read_text(encoding="utf-8"))
        self.build = workbench_tacc.prepare(self.root, spec, None, use_paired=True)
        self.scaffold = self.build["scaffold"]
        self.module = self.scaffold["modules"][0]
        self.clean = (ROOT / "cases/specs/replies/wordcount/tokenizer.py").read_text(encoding="utf-8")
        self.test_source = testgen.build_unit_test_source(
            self.module, self.build["plan"][self.module["module_id"]])
        self.write_files(self.clean)

    def write_files(self, module_source):
        path = self.root / self.module["file_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(module_source, encoding="utf-8", newline="\n")
        test_path = self.root / self.module["test_file"]
        test_path.parent.mkdir(parents=True, exist_ok=True)
        test_path.write_text(self.test_source, encoding="utf-8", newline="\n")

    def review_task(self):
        return {"task_id": "T1R", "name": "review", "kind": "review", "status": "pending",
                "attempts": 0, "suggested_role": "ai", "priority": "high",
                "write_paths": [], "design_refs": ["M-01"], "depends_on": ["T1T"]}

    def make_agent(self, **kwargs):
        runtime = agent.RealtimeAgent(self.root, mock=True,
                                      upload_path=self.root / "uploaded.json", **kwargs)
        runtime._build = self.build
        base = {"name": "task", "priority": "high", "deliverable": "d",
                "acceptance_items": ["ok"], "suggested_role": "ai", "attempts": 0}
        runtime.tasks = {
            "T1": {**base, "task_id": "T1", "name": "code", "kind": "code", "status": "done",
                   "design_refs": ["M-01"], "write_paths": [self.module["file_path"]]},
            "T1T": {**base, "task_id": "T1T", "name": "test", "kind": "test", "status": "done",
                    "depends_on": ["T1"]},
            "T1R": {**base, **self.review_task()},
        }
        runtime.order = ["T1", "T1T", "T1R"]
        return runtime

    def test_empty_and_skipped_discovery(self):
        for body in ("pass", "@unittest.skip('skip')\nclass T(unittest.TestCase):\n"
                     "    def test_one(self): self.assertTrue(True)"):
            (self.root / self.module["test_file"]).write_text("import unittest\n" + body)
            result = review_gate._run_module_tests(self.root, self.module)
            self.assertEqual(result["status"], "failed", result)

    def test_agentic_review_rejects_weakened_assertion_then_corrects_import(self):
        from unittest.mock import patch

        self.build["mode"] = "agentic"
        runtime = self.make_agent()
        self.addCleanup(runtime.close)
        runtime.auto_execute = runtime.codegen = True
        path = self.root / self.module["test_file"]
        (self.root / "spec.json").write_text("{}")
        original = "import forbidden_dependency\n" + self.test_source
        path.write_text(original, encoding="utf8")

        def edit(out_dir, **kwargs):
            self.assertNotEqual(out_dir, self.root)
            (out_dir / self.module["test_file"]).write_text(candidate, encoding="utf8")
            return {"exit_code": 0}

        with patch("agent.agentic_executor._run_cli", side_effect=edit):
            candidate = ("import unittest\nclass Check(unittest.TestCase):\n"
                         "    def test_less(self): self.assertEqual(1, 1)\n")
            evidence = runtime._execute_task(runtime.tasks["T1R"])
            self.assertNotEqual(evidence["exit_code"], 0)
            self.assertIn("TEST_BODY_CHANGED", evidence["stdout_tail"])
            self.assertEqual(path.read_text(encoding="utf8"), original)
            candidate = self.test_source
            evidence = runtime._execute_task(runtime.tasks["T1R"])
            self.assertEqual(evidence["exit_code"], 0, evidence)
            self.assertEqual(path.read_text(encoding="utf8"), candidate)

    def test_review_test_only_before_freeze(self):
        path = self.root / self.module["test_file"]
        runtime = self.make_agent(provider=lambda *a, **kw: {"code": self.test_source})
        self.addCleanup(runtime.close)
        runtime.auto_execute = runtime.codegen = True
        (self.root / "spec.json").write_text("{}")
        for frozen in (False, True):
            runtime._tacc_baseline = {"status": "frozen"} if frozen else None
            path.write_text(self.test_source + "\n# comment  \n", encoding="utf8")
            before = path.read_bytes()
            evidence = runtime._execute_task(runtime.tasks["T1R"])
            self.assertEqual(evidence["exit_code"] == 0, not frozen, evidence)
            self.assertEqual(path.read_bytes() == before, frozen)
            self.assertEqual((self.root / self.module["file_path"]).read_text(encoding="utf8"), self.clean)

    def test_review_report_is_structured_and_has_rule_file_line(self):
        self.write_files(self.clean + "\nVALUE = 1  \n")
        report = review_gate.review_module(self.root, self.module, self.scaffold, task_id="T1R")
        self.assertEqual(report["status"], "failed")
        style_rows = [row for row in report["issues"] if row["rule"] == "STYLE-W291"]
        self.assertTrue(style_rows)
        self.assertEqual(style_rows[0]["file"], self.module["file_path"])
        self.assertIsInstance(style_rows[0]["line"], int)

    def test_agent_review_task_passes_clean_and_fails_dirty(self):
        runtime = self.make_agent()
        task = runtime.tasks["T1R"]
        clean_evidence = runtime._execute_task(task)
        self.assertEqual(clean_evidence["command"], "review:deterministic")
        self.assertEqual(clean_evidence["exit_code"], 0)
        runtime._record_evidence(task, clean_evidence)
        task["status"] = "done"
        self.assertEqual(runtime._own_acceptance(task), "passed")
        report = json.loads((self.root / "reviews/T1R.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "passed")

        self.write_files(self.clean + "\nVALUE = 1  \n")
        dirty_evidence = runtime._execute_task(task)
        self.assertEqual(dirty_evidence["exit_code"], 1)
        self.assertIn("STYLE-W291", dirty_evidence["stdout_tail"])
        payload = json.loads(dirty_evidence["stdout_tail"])
        self.assertEqual(payload["status"], "failed")
        self.assertTrue(payload["issues"])
        report = json.loads((self.root / "reviews/T1R.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "failed")
        self.assertIn("file", report["issues"][0])
        self.assertIn("line", report["issues"][0])

    def test_review_repair_loop_repairs_style_violation(self):
        self.write_files(self.clean + "\nVALUE = 1  \n")
        calls = []

        def provider(system, user, request_id=None):
            calls.append(request_id)
            return {"code": CLEAN_MODULE if self.module["module_id"] == "MOD-A" else self.clean,
                    "notes": "style fixed"}

        runtime = self.make_agent(provider=provider)
        runtime.auto_execute = True
        runtime.codegen = True
        task = runtime.tasks["T1R"]
        evidence = runtime._execute_task(task)
        self.assertEqual(evidence["exit_code"], 0, evidence)
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.root / self.module["file_path"]).read_text(encoding="utf-8"),
                         self.clean)
        payload = json.loads(evidence["stdout_tail"])
        self.assertEqual(payload["repair_rounds"], 1)
        report = json.loads((self.root / "reviews/T1R.json").read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "passed")

    def test_validate_test_source_quality_tracks_testcase_helper_assertions(self):
        import codegen

        imp = self.module["import_path"]
        good_helper = (
            "import unittest\n"
            f"from {imp} import add\n"
            "class T(unittest.TestCase):\n"
            "    def check_eq(self, a, b, exp):\n"
            "        self.assertEqual(add(a, b), exp)\n"
            "    def post(self, a, b, exp):\n"
            "        self.check_eq(a, b, exp)\n"
            "    def test_via_nested_helper(self):\n"
            "        self.post(1, 2, 3)\n"
        )
        self.assertEqual(codegen.validate_test_source_quality(good_helper, self.module), [])

        empty_helper = (
            "import unittest\n"
            f"from {imp} import add\n"
            "class T(unittest.TestCase):\n"
            "    def noop(self):\n"
            "        add(1, 2)\n"
            "    def test_empty(self):\n"
            "        self.noop()\n"
        )
        self.assertIn("test_empty 没有任何断言",
                      codegen.validate_test_source_quality(empty_helper, self.module))

        tautology_helper = (
            "import unittest\n"
            f"from {imp} import add\n"
            "class T(unittest.TestCase):\n"
            "    def fake(self):\n"
            "        self.assertTrue(True)\n"
            "    def test_fake(self):\n"
            "        self.fake()\n"
        )
        self.assertIn("test_fake 只有 assertTrue(True)",
                      codegen.validate_test_source_quality(tautology_helper, self.module))


if __name__ == "__main__":
    unittest.main()
