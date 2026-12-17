import ast
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import scaffold_contract as sc  # noqa: E402
import testgen  # noqa: E402

SPECS = ROOT / "cases" / "specs"


def load_spec(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.spec.json").read_text(encoding="utf-8"))


def load_profile(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.app.json").read_text(encoding="utf-8"))


def build_pair(name: str = "calculator"):
    spec = load_spec(name)
    profile = load_profile(name)
    contract = sc.build_scaffold_contract(spec)
    return spec, profile, contract


class PlanUnitTestsTest(unittest.TestCase):
    def test_literal_types_in_exception_contexts(self):
        module = {"exports": [{"name": "handle05", "signature": "handle05(payload: str) -> str"}]}
        for context in ("self.assertRaises(TypeError)", "self.assertRaisesRegex(TypeError, 'str')",
                        "pytest.raises(TypeError)"):
            with self.subTest(context=context):
                tree = ast.parse(f"with {context}:\n    handle05(None)")
                self.assertEqual(list(testgen._call_problems(tree, module)), [])
                invalid = ast.parse(f"with {context}:\n    handle05()")
                self.assertIn("调用参数不符", " ".join(testgen._call_problems(invalid, module)))
        self.assertEqual(list(testgen._call_problems(ast.parse("handle05(123)"), module)),
                         ["handle05 参数 payload 类型不符合骨架"])

    def test_session_conflicts_and_isolated_setup(self):
        from unittest.mock import patch

        spec, profile, contract = build_pair('wordcount')
        module = contract['modules'][0]
        module.update(import_path='session_example', exports=[dict(
            name='handle04', signature='handle04(payload: str) -> str')])
        cases = profile['modules']['M-01']['unit_tests'] = [
            dict(name='reuse', category='normal', call="handle04('ans*2')", expect='10', acc=['ACC-01']),
            dict(name='zero', category='boundary', call="handle04('0')", expect='0', acc=['ACC-01']),
            dict(name='fresh', category='error', call='handle04(payload="ans*2")', raises='NameError', acc=['ACC-01'])]
        for outcome in (dict(raises='NameError'), dict(expect='0')):
            cases[-1].pop('raises', None)
            cases[-1].pop('expect', None)
            cases[-1].update(outcome)
            with self.assertRaisesRegex(testgen.TestgenError, r'reuse.*fresh.*ans\*2'):
                testgen.plan_unit_tests(spec, contract, profile)
        cases[-1].pop('expect')
        cases[-1]['raises'] = 'NameError'
        cases[0]['setup_calls'] = ["handle04('5')"]
        plan = testgen.plan_unit_tests(spec, contract, profile)['MOD-M-01']
        source = testgen.build_unit_test_source(module, plan)
        self.assertEqual(testgen.validate_unit_test_source(source, module, plan), [])
        broken = source.replace("        handle04('5')\n", '')
        self.assertIn('ans*2', str(testgen.validate_unit_test_source(broken, module, plan)))
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules), patch.object(sys, 'path', [temp] + sys.path):
            Path(temp, 'session_example.py').write_text(
                'def handle04(payload):\n    global ans\n    if payload == "ans*2": return str(ans * 2)\n'
                '    ans = int(payload)\n    return payload\n', encoding='utf8')
            scope = {'__file__': __file__}
            exec(source, scope)
            for case in plan['cases']:
                scope[testgen.test_class_name(module)](case['method']).debug()

    def test_reserved_legacy_exports_and_expression_contract(self):
        for name in ('__import__', 'print', 'type', 'class', 'x__', '__x'):
            exports = sc._module_exports({'id': 'M-07', 'name': '表达式解析',
                                          'interfaces': [f"{name}('os')"]})
            self.assertEqual(exports[0]['signature'], 'handle07(payload: str) -> str')

    def test_exception_import_and_unbound_globals(self):
        spec, profile, contract = build_pair()
        module = contract['modules'][0]
        plan = testgen.plan_unit_tests(spec, contract, profile)[module['module_id']]
        case = next(row for row in plan['cases'] if 'raises' in row)
        case['raises'] = 'ExpressionError'
        with self.assertRaises(testgen.TestgenError):
            testgen.build_unit_test_source(module, plan)
        module['exports'].append({'name': 'ExpressionError', 'kind': 'exception'})
        source = testgen.build_unit_test_source(module, plan)
        self.assertIn('ExpressionError', next(line for line in source.splitlines()
                                              if line.startswith('from ' + module['import_path'])))
        self.assertEqual(testgen.validate_unit_test_source(source, module, plan), [])
        self.assertIn('missing', str(testgen.validate_unit_test_source(source + 'missing()\n', module, plan)))

    def test_contract_rejects_arity_ast_and_padded_result(self):
        spec, profile, contract = build_pair()
        module = contract['modules'][0]
        module['exports'][0].update(signature='tokenize(payload: str) -> str', description='不额外添加首尾空白')
        for call, expected in [("tokenize('1', '2')", '1'), ("tokenize(['binary'])", '1'),
                               ("tokenize('0')", ' 0 '), ("tokenize('1')", [1])]:
            with self.subTest(call=call), self.assertRaises(testgen.TestgenError):
                profile['modules']['M-01']['unit_tests'][0].update(call=call, expect=expected)
                testgen.plan_unit_tests(spec, contract, profile)

    def test_nested_json_sequences_keep_scalar_types(self):
        from unittest.mock import Mock, patch
        spec, profile, contract = build_pair("wordcount")
        module = contract["modules"][0]
        plan = testgen.plan_unit_tests(spec, contract, profile)[module["module_id"]]
        case = plan["cases"][0]
        case["expect"] = {"rows": [["item", 1]]}
        fake = Mock()
        for signature in ("f()", "f() -> tuple", "f(x: tuple) -> list[tuple]"):
            module["exports"][0].update(signature=signature, description="")
            source = testgen.build_unit_test_source(module, plan)
            testgen.require_unit_test_quality(source, module, plan)
            scope = {"__file__": __file__}
            with patch.dict(sys.modules, {module["import_path"]: fake}), patch.object(sys, "path", sys.path[:]):
                exec(source, scope)
            run = scope[testgen.test_class_name(module)](case["method"])
            func = getattr(fake, case["export"])
            func.return_value = {"rows": (("item", 1),)}
            run.debug()
            for wrong in (True, 1.0, "1", None, 2):
                func.return_value = {"rows": [["item", wrong]]}
                with self.assertRaises(AssertionError):
                    run.debug()
            self.assertEqual(case["expect"], {"rows": [["item", 1]]})

    def test_call_scope_checked_at_planning_and_source_validation(self):
        spec, profile, contract = build_pair("wordcount")
        module = contract["modules"][0]
        case = profile["modules"]["M-01"]["unit_tests"][1]
        case["call"] = "split_words(''.join(map(lambda x: x.strip(), [s for s in sorted(['a'], reverse=True)])))"
        plan = testgen.plan_unit_tests(spec, contract, profile)["MOD-M-01"]
        source = testgen.build_unit_test_source(module, plan)
        self.assertEqual(testgen.validate_unit_test_source(source, module, plan), [])
        for expr, name in [("split_words(summarize('a'))", "summarize"),
                           ("[s for s in s]", "s"), ("(lambda x=x: x)()", "x"),
                           ("[x for x in []] + [x]", "x")]:
            with self.subTest(expr=expr):
                case["call"] = plan["cases"][1]["call"] = expr
                error = rf"UNDEFINED_SYMBOL.*MOD-M-01.*unit_tests\[1\].*\b{name}\b"
                with self.assertRaisesRegex(testgen.TestgenError, error):
                    testgen.plan_unit_tests(spec, contract, profile)
                with self.assertRaisesRegex(testgen.TestgenError, error):
                    testgen.validate_unit_test_source(source, module, plan)

    def test_distinct_non_ascii_names_do_not_collide_after_suffixing(self):
        spec, profile, contract = build_pair("wordcount")
        for case, name in zip(profile["modules"]["M-01"]["unit_tests"], ["通常", "边界", "异常"]):
            case["name"] = name
        plan = testgen.plan_unit_tests(spec, contract, profile)
        methods = [case["method"] for case in plan["MOD-M-01"]["cases"]]
        self.assertEqual(len(set(methods)), 3)
        testgen.case_mapping_entries(spec, contract, plan, external_cases=profile["external_cases"])

    def test_plan_covers_every_export_and_category(self):
        spec, profile, contract = build_pair()
        plan = testgen.plan_unit_tests(spec, contract, profile)
        self.assertEqual(list(plan), ["MOD-M-01", "MOD-M-02", "MOD-M-03"])
        self.assertEqual(len(plan["MOD-M-01"]["cases"]), 3)
        self.assertEqual(len(plan["MOD-M-02"]["cases"]), 11)
        self.assertEqual(len(plan["MOD-M-03"]["cases"]), 7)
        coverage = plan["MOD-M-02"]["coverage"]
        self.assertEqual(coverage["evaluate"],
                         {"normal": 4, "boundary": 4, "error": 3})
        self.assertEqual(plan["MOD-M-01"]["waivers"], [])

    def test_plan_is_valid_for_the_second_product_too(self):
        spec, profile, contract = build_pair("wordcount")
        plan = testgen.plan_unit_tests(spec, contract, profile)
        self.assertEqual(len(plan), 3)
        for module_id, module_plan in plan.items():
            for export, counts in module_plan["coverage"].items():
                self.assertTrue(all(count >= 1 for count in counts.values()),
                                f"{module_id}.{export} 缺类别：{counts}")

    def test_gap_is_reported_instead_of_invented(self):
        spec, profile, contract = build_pair()
        profile["modules"]["M-01"]["unit_tests"] = [
            case for case in profile["modules"]["M-01"]["unit_tests"]
            if case["category"] != "error"
        ]
        with self.assertRaisesRegex(testgen.TestgenError, "COVERAGE_GAP"):
            testgen.plan_unit_tests(spec, contract, profile)

    def test_gap_can_be_waived_with_a_reason(self):
        spec, profile, contract = build_pair()
        profile["modules"]["M-01"]["unit_tests"] = [
            case for case in profile["modules"]["M-01"]["unit_tests"]
            if case["category"] != "error"
        ]
        profile["modules"]["M-01"]["waivers"] = [
            {"export": "tokenize", "category": "error", "reason": "错误路径由入口集成测试覆盖"}
        ]
        plan = testgen.plan_unit_tests(spec, contract, profile)
        self.assertEqual(plan["MOD-M-01"]["waivers"][0]["category"], "error")

    def test_waiver_without_reason_is_rejected(self):
        spec, profile, contract = build_pair()
        profile["modules"]["M-01"]["waivers"] = [
            {"export": "tokenize", "category": "error", "reason": "  "}
        ]
        with self.assertRaisesRegex(testgen.TestgenError, "BAD_WAIVER"):
            testgen.plan_unit_tests(spec, contract, profile)

    def test_unknown_export_acceptance_or_expectation_rejected(self):
        spec, profile, contract = build_pair()
        broken = copy.deepcopy(profile)
        broken["modules"]["M-01"]["unit_tests"][0]["export"] = "no_such_export"
        with self.assertRaisesRegex(testgen.TestgenError, "BAD_CASE"):
            testgen.plan_unit_tests(spec, contract, broken)

        broken = copy.deepcopy(profile)
        broken["modules"]["M-01"]["unit_tests"][0]["acc"] = ["ACC-99"]
        with self.assertRaisesRegex(testgen.TestgenError, "规格外的 ACC"):
            testgen.plan_unit_tests(spec, contract, broken)

        broken = copy.deepcopy(profile)
        broken["modules"]["M-01"]["unit_tests"][0]["expect"] = 1
        broken["modules"]["M-01"]["unit_tests"][0]["raises"] = "ValueError"
        with self.assertRaisesRegex(testgen.TestgenError, "只能给出"):
            testgen.plan_unit_tests(spec, contract, broken)

        broken = copy.deepcopy(profile)
        broken["modules"]["M-01"]["unit_tests"][0]["call"] = "tokenize("
        with self.assertRaisesRegex(testgen.TestgenError, "合法表达式"):
            testgen.plan_unit_tests(spec, contract, broken)

    def test_zero_cases_rejected(self):
        spec, profile, contract = build_pair()
        profile["modules"]["M-01"]["unit_tests"] = []
        with self.assertRaisesRegex(testgen.TestgenError, "ZERO_CASES"):
            testgen.plan_unit_tests(spec, contract, profile)


class UnitTestSourceTest(unittest.TestCase):
    def setUp(self):
        spec, profile, contract = build_pair()
        self.contract = contract
        self.plan = testgen.plan_unit_tests(spec, contract, profile)
        self.modules = {module["module_id"]: module for module in contract["modules"]}

    def test_source_has_real_expected_value_assertions(self):
        module = self.modules["MOD-M-02"]
        source = testgen.build_unit_test_source(module, self.plan["MOD-M-02"])
        self.assertIn("class OpsTest(unittest.TestCase):", source)
        self.assertIn("self.assertEqual(evaluate('3 + 4'), 7)", source)
        self.assertIn("self.assertAlmostEqual(evaluate('0.000001 + 0.000002'), 3e-06, places=9)",
                      source)
        self.assertIn("with self.assertRaises(ZeroDivisionError) as ctx:", source)
        self.assertIn("self.assertIn('division by zero', str(ctx.exception))", source)
        self.assertIn("from calccore.ops import evaluate", source)
        self.assertIn('sys.path.insert(0, str(PROJECT_ROOT / "src"))', source)
        self.assertNotIn("skip", source)

    def test_generated_source_passes_static_quality_gate(self):
        for module_id, module_plan in self.plan.items():
            module = self.modules[module_id]
            source = testgen.build_unit_test_source(module, module_plan)
            self.assertEqual([], testgen.validate_unit_test_source(source, module, module_plan))
            tree = ast.parse(source)
            self.assertTrue(tree.body)

    def test_source_parses_for_second_product(self):
        spec, profile, contract = build_pair("wordcount")
        plan = testgen.plan_unit_tests(spec, contract, profile)
        for module in contract["modules"]:
            source = testgen.build_unit_test_source(module, plan[module["module_id"]])
            self.assertEqual([], testgen.validate_unit_test_source(
                source, module, plan[module["module_id"]]))

    def test_empty_assertion_is_rejected(self):
        module = self.modules["MOD-M-01"]
        source = (
            "import unittest\n"
            "class ParserTest(unittest.TestCase):\n"
            "    def test_normal(self):\n"
            "        self.assertTrue(True)\n"
        )
        problems = testgen.validate_unit_test_source(source, module, self.plan["MOD-M-01"])
        self.assertTrue(any("恒真" in item for item in problems), problems)
        self.assertTrue(any("用例数不足" in item for item in problems), problems)

    def test_skip_is_rejected(self):
        module = self.modules["MOD-M-01"]
        source = (
            "import unittest\n"
            "class ParserTest(unittest.TestCase):\n"
            "    @unittest.skip('later')\n"
            "    def test_normal(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        problems = testgen.validate_unit_test_source(source, module, self.plan["MOD-M-01"])
        self.assertTrue(any("skip" in item for item in problems), problems)

    def test_no_test_methods_is_rejected(self):
        module = self.modules["MOD-M-01"]
        source = "class ParserTest:\n    def helper(self):\n        pass\n"
        problems = testgen.validate_unit_test_source(source, module, self.plan["MOD-M-01"])
        self.assertIn("没有可收集的 test_* 方法", problems)

    def test_missing_test_input_is_reported(self):
        spec, profile, contract = build_pair()
        del profile["modules"]["M-02"]
        with self.assertRaisesRegex(testgen.TestgenError, "MISSING_TEST_INPUT"):
            testgen.plan_unit_tests(spec, contract, profile)


class CaseMappingTest(unittest.TestCase):
    def setUp(self):
        spec, profile, contract = build_pair()
        self.spec = spec
        self.contract = contract
        self.plan = testgen.plan_unit_tests(spec, contract, profile)
        self.entries = testgen.case_mapping_entries(
            spec, contract, self.plan, external_cases=profile.get("external_cases"))

    def test_mapping_covers_all_acceptance_ids_and_validates(self):
        document = testgen.build_case_mapping_document(self.entries)
        self.assertEqual([], testgen.validate_case_mapping(document))
        covered = {entry["acceptance_ids"][0] for entry in self.entries}
        self.assertEqual(covered, {"ACC-01", "ACC-02", "ACC-03", "ACC-04", "ACC-05", "ACC-06"})

    def test_test_ref_points_to_a_real_generated_method(self):
        for module in self.contract["modules"]:
            source = testgen.build_unit_test_source(module, self.plan[module["module_id"]])
            methods = {node.name for node in ast.walk(ast.parse(source))
                       if isinstance(node, ast.FunctionDef)}
            prefix = Path(module["test_file"]).with_suffix("").as_posix().replace("/", ".")
            refs = [entry["test_ref"] for entry in self.entries
                    if entry["test_ref"].startswith(prefix + ".")]
            self.assertTrue(refs)
            for ref in refs:
                self.assertIn(ref.rsplit(".", 1)[-1], methods)

    def test_mapping_rejects_missing_acceptance(self):
        plan = copy.deepcopy(self.plan)
        for case in plan["MOD-M-03"]["cases"]:
            if "ACC-06" in case["acc"]:
                case["acc"] = ["ACC-03"]
        with self.assertRaisesRegex(testgen.TestgenError, "ACC_GAP"):
            testgen.case_mapping_entries(
                self.spec, self.contract, plan, external_cases=None)

    def test_mapping_rejects_unknown_external_acceptance(self):
        with self.assertRaisesRegex(testgen.TestgenError, "规格外 ACC"):
            testgen.case_mapping_entries(
                self.spec, self.contract, self.plan,
                external_cases=[{"acc": "ACC-99", "category": "normal",
                                 "expected": {"stdout": "x"}}])

    def test_unit_cases_use_member6_runner_contract(self):
        for entry in self.entries:
            if entry["level"] == "unit":
                self.assertEqual({"exit_code": 0}, entry["expected"])
                self.assertTrue(entry["module_ids"])
                self.assertTrue(entry["export_refs"])
            else:
                self.assertEqual("external", entry["level"])
                self.assertTrue(entry["execution"]["command"])
                self.assertTrue(set(entry["expected"]) <= {"stdout", "stderr", "exit_code"})

    def test_external_case_without_execution_is_rejected(self):
        with self.assertRaisesRegex(testgen.TestgenError, "execution.command"):
            testgen.case_mapping_entries(
                self.spec, self.contract, self.plan,
                external_cases=[{"acc": "ACC-06", "category": "normal",
                                 "test_ref": "cli:probe",
                                 "expected": {"exit_code": 0}}])

    def test_missing_acceptance_scenario_is_rejected(self):
        plan = copy.deepcopy(self.plan)
        for module_plan in plan.values():
            module_plan["cases"] = [
                case for case in module_plan["cases"]
                if not ("ACC-06" in case["acc"] and case["category"] == "normal")
            ]
        with self.assertRaisesRegex(testgen.TestgenError, "COVERAGE_GAP"):
            testgen.case_mapping_entries(
                self.spec, self.contract, plan,
                external_cases=load_profile()["external_cases"])

    def test_same_test_cannot_fake_two_scenarios(self):
        plan = copy.deepcopy(self.plan)
        source = next(case for case in plan["MOD-M-02"]["cases"]
                      if case["acc"] == ["ACC-02"] and case["category"] == "normal")
        duplicate = copy.deepcopy(source)
        duplicate["category"] = "error"  # 同一 test_ref 换 category 冒充另一场景
        plan["MOD-M-02"]["cases"].append(duplicate)
        with self.assertRaisesRegex(testgen.TestgenError, "SCENARIO_REUSED"):
            testgen.case_mapping_entries(
                self.spec, self.contract, plan,
                external_cases=load_profile()["external_cases"])

    def test_write_case_mapping_uses_lf_and_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "tests" / "t_acc_cases.json"
            testgen.write_case_mapping(target, testgen.build_case_mapping_document(self.entries))
            raw = target.read_bytes()
            self.assertNotIn(b"\r\n", raw)
            self.assertEqual([], testgen.validate_case_mapping(json.loads(raw.decode("utf-8"))))

    def test_sys_path_roots(self):
        roots = testgen.sys_path_roots(self.contract["modules"])
        self.assertEqual(["src"], roots)
        self.assertEqual(["src"], testgen.sys_path_roots(
            [{"file_path": "src/app/service.py", "import_path": "app.service"}]))
        self.assertEqual(["."], testgen.sys_path_roots(
            [{"file_path": "entry.py", "import_path": "entry"}]))

    def test_class_and_method_names_are_stable_identifiers(self):
        module = {"file_path": "src/app/my_service.py"}
        self.assertEqual(testgen.test_class_name(module), "MyServiceTest")
        case = {"name": "normal add 1"}
        self.assertEqual(testgen.test_method_name(case), "test_normal_add_1")


if __name__ == "__main__":
    unittest.main()
