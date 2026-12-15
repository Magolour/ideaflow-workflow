import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import assembly  # noqa: E402
import repair  # noqa: E402
import scaffold_contract as sc  # noqa: E402
import testgen  # noqa: E402

SPECS = ROOT / "cases" / "specs"


class SiblingContextTest(unittest.TestCase):
    def test_real_signatures_reach_generation_and_repair(self):
        import codegen
        contract = sc.build_scaffold_contract(load_spec("wordcount"))
        upstream, target = contract["modules"][:2]
        name = upstream["exports"][0]["name"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / upstream["file_path"]
            path.parent.mkdir(parents=True)
            path.write_text("raise RuntimeError('must not import')\n"
                            f"def {name}(row: tuple, /, *, limit: int = 2) -> str:\n"
                            '    """First line.\nHidden line."""\n'
                            'def _private(): pass', encoding="utf8")
            for key in ("file_path", "test_file"):
                file = root / target[key]
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            for invoke in (
                lambda chat: codegen.generate_scaffolded({}, root, chat, target, contract),
                lambda chat: repair.apply_module_repair(root, target, contract, "failed", chat),
            ):
                with self.subTest(invoke=invoke):
                    chat = mock.Mock(side_effect=StopIteration)
                    with self.assertRaises(StopIteration):
                        invoke(chat)
                    prompt = chat.call_args.args[1]
                    self.assertIn(upstream["import_path"], prompt)
                    self.assertRegex(prompt, rf"{name}\(row: tuple, /, \*, limit: int\s*=\s*2\) -> str")
                    self.assertIn("First line.", prompt)
                    self.assertNotIn("Hidden line", prompt)
                    self.assertNotIn("_private", prompt)


def load_spec(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.spec.json").read_text(encoding="utf-8"))


def load_profile(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.app.json").read_text(encoding="utf-8"))


def prepare(tmp: str):
    spec, profile = load_spec(), load_profile()
    root = Path(tmp)
    contract = sc.write_stage1(root, spec, profile=profile)["scaffold"]
    replies = SPECS / "replies" / "calculator"
    for module in contract["modules"]:
        source = (replies / Path(module["file_path"]).name).read_text(encoding="utf-8")
        target = root / module["file_path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8", newline="\n")
    plan = testgen.plan_unit_tests(spec, contract, profile)
    for module in contract["modules"]:
        target = root / module["test_file"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(testgen.build_unit_test_source(module, plan[module["module_id"]]),
                          encoding="utf-8", newline="\n")
    entry = assembly.generate_entry_source(contract, profile)
    (root / "main.py").write_text(entry, encoding="utf-8", newline="\n")
    (root / "tests" / "__init__.py").write_text('"""tests"""\n', encoding="utf-8")
    modules = {module["module_id"]: module for module in contract["modules"]}
    return root, spec, profile, contract, plan, modules


BROKEN_CODE = '''"""求值模块（含 bug，用于返修演练）。"""

from calccore.parser import tokenize


def evaluate(expression: str) -> float:
    tokens = tokenize(expression)
    if len(tokens) != 3:
        raise ValueError("invalid expression")
    left, operator, right = float(tokens[0]), tokens[1], float(tokens[2])
    if operator == "+":
        return left - right
    if operator == "-":
        return left + right
    if operator == "*":
        return left * right
    if right == 0:
        raise ZeroDivisionError("division by zero")
    return left / right
'''


class ParseFailureTest(unittest.TestCase):
    def test_parses_unittest_failure(self):
        text = (
            "FAIL: test_integer_addition (tests.test_ops.OpsTest.test_integer_addition)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            '  File "project/tests/test_ops.py", line 21, in test_integer_addition\n'
            "    self.assertEqual(evaluate('3 + 4'), 7)\n"
            "AssertionError: -1.0 != 7\n"
            "\n"
            "----------------------------------------------------------------------\n"
            "Ran 7 tests in 0.001s\n"
            "\n"
            "FAILED (failures=1)\n"
        )
        failure = repair.parse_failure(text)
        self.assertEqual(failure["failing_tests"][0]["test"], "test_integer_addition")
        self.assertIn("tests.test_ops.OpsTest", failure["failing_tests"][0]["ref"])
        self.assertEqual(failure["errors"][0]["type"], "AssertionError")
        self.assertEqual(failure["errors"][0]["message"], "-1.0 != 7")
        self.assertEqual(failure["locations"][0]["file"], "project/tests/test_ops.py")
        self.assertEqual(failure["locations"][0]["line"], 21)
        self.assertEqual(failure["summary"], "FAILED (failures=1)")

    def test_parses_error_and_empty_text(self):
        failure = repair.parse_failure(
            "ERROR: test_x (tests.test_ops.OpsTest.test_x)\n"
            "ModuleNotFoundError: No module named 'x'\n")
        self.assertEqual(failure["errors"][0]["type"], "ModuleNotFoundError")
        empty = repair.parse_failure("")
        self.assertEqual(empty["failing_tests"], [])
        self.assertEqual(empty["summary"], "")


class TestBaselineTest(unittest.TestCase):
    def test_snapshot_detects_test_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _, _, contract, _, _ = prepare(tmp)
            baseline = repair.snapshot_tests(root, contract)
            self.assertIn("tests/test_ops.py", baseline)
            self.assertEqual([], repair.verify_tests_unchanged(root, contract, baseline))
            target = root / "tests" / "test_ops.py"
            target.write_text(target.read_text(encoding="utf-8") + "# weakened\n",
                              encoding="utf-8")
            self.assertEqual(["tests/test_ops.py"],
                             repair.verify_tests_unchanged(root, contract, baseline))

    def test_snapshot_ignores_pycache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, _, _, contract, _, _ = prepare(tmp)
            (root / "tests" / "__pycache__").mkdir()
            (root / "tests" / "__pycache__" / "x.pyc").write_bytes(b"0")
            self.assertFalse(any("__pycache__" in key
                                 for key in repair.snapshot_tests(root, contract)))


class ModuleRepairTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root, self.spec, self.profile, self.contract, _, self.modules = prepare(
            self.tmp.name)
        self.module = self.modules["MOD-M-02"]
        self.module_path = self.root / self.module["file_path"]
        self.module_path.write_text(BROKEN_CODE, encoding="utf-8", newline="\n")
        self.fixed = (SPECS / "replies" / "calculator" / "ops.py").read_text(encoding="utf-8")

    def test_repair_rewrites_only_the_module(self):
        baseline = repair.snapshot_tests(self.root, self.contract)
        outcome = repair.apply_module_repair(
            self.root, self.module, self.contract,
            {"errors": [{"type": "AssertionError", "message": "-1.0 != 7"}]},
            lambda system, user: {"code": self.fixed, "notes": "交换了加减"},
            round_no=1)
        self.assertTrue(outcome["changed"])
        self.assertEqual(outcome["path"], "src/calccore/ops.py")
        self.assertEqual(self.module_path.read_text(encoding="utf-8"), self.fixed)
        self.assertEqual([], repair.verify_tests_unchanged(self.root, self.contract, baseline))

    def test_repair_rejects_code_violating_contract(self):
        with self.assertRaisesRegex(repair.RepairError, "CONTRACT_VIOLATION"):
            repair.apply_module_repair(
                self.root, self.module, self.contract, {},
                lambda system, user: {"code": "def other():\n    return 1\n"})
        self.assertEqual(self.module_path.read_text(encoding="utf-8"), BROKEN_CODE)

    def test_repair_rejects_weak_test_code_from_reply(self):
        with self.assertRaisesRegex(repair.RepairError, "SYNTAX_ERROR|EMPTY_CODE"):
            repair.apply_module_repair(
                self.root, self.module, self.contract, {},
                lambda system, user: {"test_code": "def broken(:\n"})

    def test_repair_proposal_bumps_scaffold_revision(self):
        outcome = repair.apply_module_repair(
            self.root, self.module, self.contract, {},
            lambda system, user: {"proposal": {"reason": "单测要求与规格验收项冲突",
                                                "changes": "拆分 evaluate"}})
        self.assertFalse(outcome["changed"])
        self.assertIn("proposal", outcome)
        revised = repair.propose_revision(self.contract, outcome["proposal"])
        self.assertEqual(revised["revision"], self.contract["revision"] + 1)
        self.assertIn("单测要求与规格验收项冲突", revised["revision_reason"])
        repair.write_scaffold(self.root, revised)
        written = json.loads((self.root / "scaffold_contract.json").read_text(encoding="utf-8"))
        self.assertEqual(written["revision"], 2)

    def test_missing_module_or_test_is_reported(self):
        module = dict(self.module, test_file="tests/test_missing.py")
        with self.assertRaisesRegex(repair.RepairError, "TEST_MISSING"):
            repair.apply_module_repair(self.root, module, self.contract, {},
                                       lambda system, user: {"code": self.fixed})
        module = dict(self.module, file_path="src/calccore/missing.py")
        with self.assertRaisesRegex(repair.RepairError, "MODULE_MISSING"):
            repair.apply_module_repair(self.root, module, self.contract, {},
                                       lambda system, user: {"code": self.fixed})

    def test_test_mutation_guard_blocks_commit(self):
        with mock.patch.object(repair, "verify_tests_unchanged",
                               return_value=["tests/test_ops.py"]):
            with self.assertRaisesRegex(repair.RepairError, "TEST_MUTATION"):
                repair.apply_module_repair(
                    self.root, self.module, self.contract, {},
                    lambda system, user: {"code": self.fixed})

    def test_prompt_contains_contract_and_forbids_test_edits(self):
        system, user = repair.build_module_repair_prompt(
            self.module, self.contract, BROKEN_CODE,
            "class OpsTest: ...", {"errors": []}, round_no=1)
        self.assertIn("禁止修改", system)
        self.assertIn("MOD-M-02", user)
        self.assertIn("allowed_imports", user)
        self.assertIn("冻结的单测", user)


class IntegrationRepairTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root, self.spec, self.profile, self.contract, _, self.modules = prepare(
            self.tmp.name)
        self.entry = (self.root / "main.py").read_text(encoding="utf-8")

    def test_repair_entry_from_failure(self):
        outcome = repair.apply_integration_repair(
            self.root, self.contract,
            {"summary": "FAILED (failures=1)"},
            lambda system, user: {"target": "entry", "code": self.entry,
                                  "notes": "修正入口错误映射"},
            round_no=1)
        self.assertTrue(outcome["changed"])
        self.assertEqual(outcome["target"], "entry")
        self.assertEqual(outcome["path"], "main.py")
        self.assertEqual((self.root / "main.py").read_text(encoding="utf-8"), self.entry)

    def test_repair_module_from_failure(self):
        module = self.modules["MOD-M-01"]
        fixed = (SPECS / "replies" / "calculator" / "parser.py").read_text(encoding="utf-8")
        outcome = repair.apply_integration_repair(
            self.root, self.contract, {},
            lambda system, user: {"target": "MOD-M-01", "code": fixed})
        self.assertEqual(outcome["path"], "src/calccore/parser.py")
        self.assertEqual((self.root / module["file_path"]).read_text(encoding="utf-8"), fixed)

    def test_bad_target_rejected(self):
        with self.assertRaisesRegex(repair.RepairError, "BAD_TARGET"):
            repair.apply_integration_repair(
                self.root, self.contract, {},
                lambda system, user: {"target": "tests/test_ops.py", "code": self.entry})
        with self.assertRaisesRegex(repair.RepairError, "BAD_TARGET"):
            repair.apply_integration_repair(
                self.root, self.contract, {},
                lambda system, user: {"target": "MOD-M-99", "code": self.entry})

    def test_shell_entry_rejected(self):
        shell = "import sys\n\ndef main(argv=None):\n    print(7)\n    return 0\n"
        with self.assertRaisesRegex(repair.RepairError, "SHELL_ENTRY"):
            repair.apply_integration_repair(
                self.root, self.contract, {},
                lambda system, user: {"target": "entry", "code": shell})

    def test_proposal_does_not_write(self):
        before = (self.root / "main.py").read_text(encoding="utf-8")
        outcome = repair.apply_integration_repair(
            self.root, self.contract, {},
            lambda system, user: {"proposal": {"reason": "入口契约缺少参数约束"}})
        self.assertIn("proposal", outcome)
        self.assertEqual((self.root / "main.py").read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
