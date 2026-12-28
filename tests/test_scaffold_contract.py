import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import scaffold_contract as sc  # noqa: E402

SPECS = ROOT / "cases" / "specs"


def load_spec(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.spec.json").read_text(encoding="utf-8"))


def load_profile(name: str = "calculator") -> dict:
    return json.loads((SPECS / f"{name}.app.json").read_text(encoding="utf-8"))


class ScaffoldContractTest(unittest.TestCase):
    def test_nested_schema_error_has_json_path(self):
        errors = sc.validate_contract({"health_check": {"expected_stdout_contains": ["ok"]}},
                                      "app-manifest.schema.json")
        self.assertTrue(any(e.startswith("$.health_check.expected_stdout_contains: ") for e in errors))

    def test_calculator_spec_is_a_valid_v2_spec(self):
        errors = sc.validate_contract(load_spec("calculator"), "spec.schema.json")
        self.assertEqual([], errors)
        self.assertEqual([], sc.validate_contract(load_spec("wordcount"), "spec.schema.json"))

    def test_contract_matches_frozen_schema(self):
        contract = sc.build_scaffold_contract(load_spec())
        self.assertEqual([], sc.validate_contract(contract, "scaffold-contract.schema.json"))
        self.assertEqual(contract["schema_version"], "v2")
        self.assertEqual(contract["revision"], 1)
        self.assertEqual(contract["scaffold_id"], "SCF-CALC-AUTO-001")
        self.assertEqual(contract["root_package"], "src/calccore")
        self.assertIn("tests", contract["directories"])
        self.assertIn("src/calccore", contract["directories"])

    def test_modules_carry_paths_tests_exports_and_imports(self):
        contract = sc.build_scaffold_contract(load_spec())
        modules = {module["module_id"]: module for module in contract["modules"]}
        self.assertEqual(list(modules), ["MOD-M-01", "MOD-M-02", "MOD-M-03"])
        self.assertEqual(modules["MOD-M-02"]["file_path"], "src/calccore/ops.py")
        self.assertEqual(modules["MOD-M-02"]["import_path"], "calccore.ops")
        self.assertEqual(modules["MOD-M-02"]["test_file"], "tests/test_ops.py")
        self.assertEqual(modules["MOD-M-02"]["allowed_imports"], ["MOD-M-01"])
        self.assertEqual(modules["MOD-M-01"]["task_id"], "T1")
        names = [export["name"] for export in modules["MOD-M-02"]["exports"]]
        self.assertEqual(names, ["evaluate"])
        test_files = [module["test_file"] for module in contract["modules"]]
        self.assertEqual(len(test_files), len(set(test_files)))

    def test_assembly_declares_entry_and_anti_shell_list(self):
        contract = sc.build_scaffold_contract(load_spec())
        assembly = contract["assembly"]
        self.assertEqual(assembly["entry_file"], "main.py")
        self.assertEqual(assembly["integration_test_file"], "tests/test_integration.py")
        self.assertEqual(assembly["manifest_path"], "app_manifest.json")
        self.assertEqual(assembly["must_import_modules"],
                         ["MOD-M-01", "MOD-M-02", "MOD-M-03"])

    def test_testing_layout_forbids_py_compile_and_test_mutation(self):
        testing = sc.build_scaffold_contract(load_spec())["testing"]
        self.assertEqual(testing["framework"], "unittest")
        self.assertFalse(testing["allow_test_mutation_in_heal"])
        self.assertNotIn("py_compile", " ".join(testing["unit_command"]))
        self.assertNotIn("py_compile", " ".join(testing["integration_command"]))
        self.assertIn("unittest", testing["unit_command"])

    def test_manifest_draft_is_schema_valid_and_cites_acceptance(self):
        spec = load_spec()
        contract = sc.build_scaffold_contract(spec)
        manifest = sc.build_manifest_draft(spec, contract, profile=load_profile())
        self.assertEqual([], sc.validate_contract(manifest, "app-manifest.schema.json"))
        self.assertEqual(manifest["stage"], "draft")
        self.assertEqual(manifest["manifest_id"], "MAN-CALC-AUTO-001")
        self.assertEqual(manifest["entrypoint"]["path"], "main.py")
        self.assertEqual(manifest["functional_check"]["covers_acceptance_ids"],
                         ["ACC-01", "ACC-02", "ACC-03", "ACC-04", "ACC-05", "ACC-06"])
        self.assertTrue(manifest["entrypoint"]["usage_examples"][0].startswith("python main.py"))

    def test_manifest_draft_without_profile_stays_generic(self):
        spec = load_spec("wordcount")
        contract = sc.build_scaffold_contract(spec)
        manifest = sc.build_manifest_draft(spec, contract)
        self.assertEqual([], sc.validate_contract(manifest, "app-manifest.schema.json"))
        self.assertEqual(manifest["app_type"], "cli")
        self.assertEqual(manifest["health_check"]["mode"], "import_check")
        self.assertEqual(manifest["user_journeys"][0]["journey_id"], "UJ-01")

    def test_write_stage1_writes_lf_contracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = sc.write_stage1(tmp, load_spec(), profile=load_profile())
            root = Path(tmp)
            for relative in (result["scaffold_path"], result["manifest_path"]):
                self.assertTrue((root / relative).is_file())
            raw = (root / "scaffold_contract.json").read_bytes()
            self.assertNotIn(b"\r\n", raw)
            self.assertEqual(json.loads(raw.decode("utf-8"))["revision"], 1)

    def test_revision_proposal_increments_and_records_reason(self):
        contract = sc.build_scaffold_contract(load_spec())
        revised = sc.revise_scaffold(contract, "测试要求与验收项冲突")
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(revised["revision_reason"], "测试要求与验收项冲突")
        self.assertEqual(contract["revision"], 1, "原契约不能被原地修改")
        self.assertEqual([], sc.validate_contract(revised, "scaffold-contract.schema.json"))
        with self.assertRaisesRegex(sc.ScaffoldError, "BAD_REVISION_REASON"):
            sc.revise_scaffold(contract, "  ")

    def test_missing_interfaces_reports_gap_instead_of_inventing(self):
        spec = load_spec()
        spec["modules"][0]["interfaces"] = []
        with self.assertRaisesRegex(sc.ScaffoldError, "MISSING_INTERFACES"):
            sc.build_scaffold_contract(spec)

    def test_multiple_python_paths_rejected(self):
        spec = load_spec()
        spec["modules"][0]["write_paths"] = ["src/calccore/parser.py", "src/calccore/lexer.py"]
        with self.assertRaisesRegex(sc.ScaffoldError, "MULTI_PYTHON_PATH"):
            sc.build_scaffold_contract(spec)

    def test_multi_file_web_asset_module_keeps_additional_files(self):
        spec = {
            "spec_id": "SPEC-WEB-1",
            "app_type": "web",
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "multi_file",
                "launch": "http", "entry": "web/index.html", "allows_backend": False,
                "offline": True, "allows_network": False,
                "allows_external_dependencies": False,
                "required_artifacts": ["web/index.html", "web/admin.html", "web/student.html"],
                "source": "user_requirement",
            },
            "acceptance": [{"id": "ACC-01", "text": "页面可用", "module_ids": ["M-01"]}],
            "modules": [{
                "id": "M-01", "name": "页面",
                "write_paths": ["web/index.html", "web/admin.html", "web/student.html"],
                "interfaces": [],
            }],
        }
        contract = sc.build_scaffold_contract(spec)
        module = contract["modules"][0]
        self.assertEqual(module["file_path"], "web/index.html")
        self.assertEqual(module.get("additional_files"),
                         ["web/admin.html", "web/student.html"])
        self.assertEqual([], sc.validate_contract(contract, "scaffold-contract.schema.json"))

    def test_web_directory_only_asset_module_expands_without_python_interfaces(self):
        spec = {
            "spec_id": "SPEC-WEB-DIR-1",
            "app_type": "web",
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "multi_file",
                "launch": "http", "entry": "app.py", "allows_backend": True,
                "offline": True, "allows_network": False,
                "allows_external_dependencies": False,
                "required_artifacts": ["app.py", "web/index.html"],
                "source": "user_requirement",
            },
            "acceptance": [{"id": "ACC-01", "text": "前端页面可用", "module_ids": ["M-10"]}],
            "modules": [{
                "id": "M-10", "name": "界面体验",
                "write_paths": ["web/"],
                "interfaces": [],
            }],
        }
        contract = sc.build_scaffold_contract(spec)
        module = contract["modules"][0]
        self.assertEqual(module["language"], "html")
        self.assertEqual(module["file_path"], "web/index.html")
        self.assertEqual(module.get("additional_files"), ["web/app.css", "web/app.js"])
        self.assertEqual(module["exports"], [])
        self.assertEqual([], sc.validate_contract(contract, "scaffold-contract.schema.json"))

    def test_web_module_with_python_main_and_assets_keeps_additional_files(self):
        spec = {
            "spec_id": "SPEC-WEB-2",
            "app_type": "web",
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "multi_file",
                "launch": "http", "entry": "web/login.html", "allows_backend": True,
                "offline": True, "allows_network": False,
                "allows_external_dependencies": False,
                "required_artifacts": ["server.py", "web/login.html", "web/admin.html"],
                "source": "user_requirement",
            },
            "acceptance": [{"id": "ACC-01", "text": "页面可用", "module_ids": ["M-01"]}],
            "modules": [{
                "id": "M-01", "name": "运行入口",
                "write_paths": ["start.sh", "server.py", "web/login.html",
                                "web/admin.html", "web/app.js"],
                "interfaces": [{
                    "name": "handle_request",
                    "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
                    "input_contract": "method 为 HTTP 方法，path 为请求路径，payload 为 JSON 请求体",
                    "output_contract": "返回 (status_code, json_body) 二元组",
                    "errors": ["ValueError"],
                    "caller": "start.sh",
                }],
            }],
        }
        contract = sc.build_scaffold_contract(spec)
        module = contract["modules"][0]
        self.assertEqual(module["file_path"], "server.py")
        self.assertEqual(module["additional_files"],
                         ["web/login.html", "web/admin.html", "web/app.js"])
        self.assertEqual([], sc.validate_contract(contract, "scaffold-contract.schema.json"))

    def test_web_natural_language_entry_falls_back_to_concrete_entry(self):
        spec = {
            "spec_id": "SPEC-WEB-3",
            "app_type": "web",
            "delivery_contract": {
                "app_type": "web", "interaction": "web", "delivery": "multi_file",
                "launch": "http", "entry": "前端登录页", "allows_backend": True,
                "offline": True, "allows_network": False,
                "allows_external_dependencies": False,
                "required_artifacts": ["多页面前端源码", "本地后端源码"],
                "source": "user_requirement",
            },
            "acceptance": [{"id": "ACC-01", "text": "服务可用", "module_ids": ["M-01"]}],
            "modules": [{
                "id": "M-01", "name": "运行入口", "write_paths": ["server.py"],
                "interfaces": [{
                    "name": "handle_request",
                    "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
                    "input_contract": "method/path/payload",
                    "output_contract": "status 与 JSON",
                    "errors": ["ValueError"], "caller": "main.py",
                }],
            }],
        }
        contract = sc.build_scaffold_contract(spec)
        self.assertEqual(contract["assembly"]["entry_file"], "main.py")

    def test_unknown_dependency_rejected(self):
        spec = load_spec()
        spec["modules"][1]["depends_on"] = ["M-99"]
        with self.assertRaisesRegex(sc.ScaffoldError, "UNKNOWN_DEPENDENCY"):
            sc.build_scaffold_contract(spec)

    def test_import_cycle_rejected(self):
        spec = load_spec()
        spec["modules"][0]["depends_on"] = ["M-03"]
        spec["modules"][2]["depends_on"] = ["M-01"]
        with self.assertRaisesRegex(sc.ScaffoldError, "IMPORT_CYCLE"):
            sc.build_scaffold_contract(spec)

    def test_duplicate_and_missing_modules_rejected(self):
        spec = load_spec()
        spec["modules"].append(dict(spec["modules"][0]))
        with self.assertRaisesRegex(sc.ScaffoldError, "DUPLICATE_MODULE"):
            sc.build_scaffold_contract(spec)
        with self.assertRaisesRegex(sc.ScaffoldError, "MISSING_MODULES"):
            sc.build_scaffold_contract({"spec_id": "SPEC-X-1", "modules": []})

    def test_unsafe_paths_rejected(self):
        spec = load_spec()
        spec["modules"][0]["write_paths"] = ["../evil.py"]
        with self.assertRaisesRegex(sc.ScaffoldError, "UNSAFE_PATH"):
            sc.build_scaffold_contract(spec)
        spec = load_spec()
        spec["modules"][0]["write_paths"] = ["C:/evil.py"]
        with self.assertRaisesRegex(sc.ScaffoldError, "UNSAFE_PATH"):
            sc.build_scaffold_contract(spec)

    def test_bad_spec_id_and_acceptance_rejected(self):
        spec = load_spec()
        spec["spec_id"] = "CALC-1"
        with self.assertRaisesRegex(sc.ScaffoldError, "BAD_SPEC_ID"):
            sc.build_scaffold_contract(spec)
        spec = load_spec()
        spec["acceptance"] = [{"id": "AC-01", "requirement_id": "R-01",
                               "criterion": "c", "verify": "v"}]
        with self.assertRaisesRegex(sc.ScaffoldError, "BAD_ACCEPTANCE"):
            sc.build_scaffold_contract(spec)

    def test_duplicate_test_files_get_distinct_paths(self):
        spec = load_spec()
        spec["modules"][1]["write_paths"] = ["src/other/parser.py"]
        spec["modules"][1]["depends_on"] = []
        spec["modules"][1]["interfaces"] = ["other(expression)"]
        contract = sc.build_scaffold_contract(spec)
        tests = [module["test_file"] for module in contract["modules"]]
        self.assertEqual(len(tests), len(set(tests)))
        self.assertIn("tests/test_other_parser.py", tests)

    def test_derived_package_when_write_paths_empty(self):
        spec = load_spec()
        for module in spec["modules"]:
            module["write_paths"] = []
        contract = sc.build_scaffold_contract(spec, package="demo")
        self.assertEqual(contract["root_package"], "src/demo")
        self.assertEqual(contract["modules"][0]["file_path"], "src/demo/m_01.py")
        self.assertEqual(contract["modules"][0]["import_path"], "demo.m_01")

    def test_shared_exceptions_carry_exit_codes(self):
        spec = load_spec()
        spec["modules"][2]["interfaces"] = [
            "format_result(value)",
            {
                "name": "SummaryInputError",
                "signature": "class SummaryInputError(ValueError)",
                "description": "input error：参数不合法时抛出",
            },
        ]
        contract = sc.build_scaffold_contract(spec)
        self.assertEqual(contract["shared_exceptions"][0]["name"], "SummaryInputError")
        self.assertEqual(contract["shared_exceptions"][0]["defined_in"], "MOD-M-03")
        self.assertEqual(contract["shared_exceptions"][0]["exit_code"], 2)

    def test_interface_with_def_or_class_prefix_is_parsed(self):
        spec = load_spec()
        spec["modules"][0]["interfaces"] = ["def tokenize(expression: str) -> list[str]"]
        spec["modules"][2]["interfaces"] = ["class FormattingError(ValueError)"]
        contract = sc.build_scaffold_contract(spec)
        exports = {module["module_id"]: module["exports"] for module in contract["modules"]}
        self.assertEqual(exports["MOD-M-01"][0]["name"], "tokenize")
        self.assertEqual(exports["MOD-M-01"][0]["kind"], "function")
        self.assertEqual(exports["MOD-M-03"][0]["name"], "FormattingError")
        self.assertEqual(exports["MOD-M-03"][0]["kind"], "exception")

    def test_normal_example_contract_still_valid(self):
        example = json.loads((ROOT / "contracts" / "examples" /
                              "scaffold-contract.normal.json").read_text(encoding="utf-8"))
        self.assertEqual([], sc.validate_contract(example, "scaffold-contract.schema.json"))


if __name__ == "__main__":
    unittest.main()


class InterfaceContractTest(unittest.TestCase):
    def test_exports_carry_params_returns_errors_and_acceptance_refs(self):
        spec = load_spec()
        contract = sc.build_scaffold_contract(spec)
        self.assertRegex(contract["contract_hash"], r"^[a-f0-9]{64}$")
        module = contract["modules"][0]
        self.assertEqual(module["contract_version"], 1)
        self.assertTrue(module["acceptance_ids"])
        export = module["exports"][0]
        self.assertTrue(export["params"] or export["signature"].endswith("()"))
        self.assertIn("type", export["returns"])
        self.assertIn("errors", export)
        self.assertTrue(export["input_contract"])
        self.assertTrue(export["output_contract"])
        self.assertTrue(export["caller"])

    def test_ambiguous_payload_contract_is_rejected(self):
        spec = load_spec()
        module = spec["modules"][0]
        module["name"] = "账户余额"
        module["responsibility"] = "保存账户余额"
        module["acceptance_items"] = []
        module["interfaces"] = [{"name": "handle01", "input": "{payload}",
                                 "output": "处理结果"}]
        with self.assertRaisesRegex(sc.ScaffoldError, "AMBIGUOUS_INTERFACE"):
            sc.build_scaffold_contract(spec)

    def _strict_spec(self, signature: str) -> dict:
        spec = load_spec()
        spec["acceptance"][0]["input"] = "终端执行 calc 2 + 3"
        spec["acceptance"][0]["expected"] = "stdout 输出 5"

        spec["app_type"] = "cli"
        spec["delivery_contract"] = {
            "app_type": "cli", "capability": "cli", "supported": True,
            "interaction": "cli", "delivery": "multi_file", "launch": "command",
            "entry": "main.py",
            "offline": True, "allows_backend": False, "allows_network": False,
            "allows_external_dependencies": False, "required_artifacts": [],
            "source": "user_requirement", "decisions": [], "reviewed": False,
            "review_status": "not_required", "review": {},
        }

        def iface(name: str, sig: str) -> dict:
            return {"name": name, "signature": sig, "input_contract": "输入内容",
                    "output_contract": "处理结果", "errors": [], "caller": "应用层"}

        spec["modules"][0]["interfaces"] = [iface("tokenize", signature)]
        spec["modules"][1]["interfaces"] = [iface("evaluate", "evaluate(expression: str) -> str")]
        spec["modules"][2]["interfaces"] = [iface("format_result", "format_result(value: str) -> str")]
        return spec

    def test_strict_signature_preserves_all_parameter_kinds(self):
        signature = ("tokenize(value: str, /, mode: str = 'add', *args: str, "
                     "flag: bool = False, **kwargs: str) -> str")
        contract = sc.build_scaffold_contract(self._strict_spec(signature))
        self.assertEqual([], sc.validate_contract(contract, "scaffold-contract.schema.json"))
        params = {row["name"]: row for row in contract["modules"][0]["exports"][0]["params"]}
        self.assertEqual(params["value"]["kind"], "positional_only")
        self.assertTrue(params["value"]["required"])
        self.assertEqual(params["mode"]["kind"], "positional_or_keyword")
        self.assertFalse(params["mode"]["required"])
        self.assertEqual(params["mode"]["default"], "'add'")
        self.assertEqual(params["args"]["kind"], "var_positional")
        self.assertEqual(params["flag"]["kind"], "keyword_only")
        self.assertEqual(params["flag"]["default"], "False")
        self.assertEqual(params["kwargs"]["kind"], "var_keyword")

    def test_untyped_keyword_only_parameter_is_rejected_not_dropped(self):
        with self.assertRaisesRegex(sc.ScaffoldError, "AMBIGUOUS_INTERFACE"):
            sc.build_scaffold_contract(self._strict_spec("tokenize(value: str, *, mode) -> str"))
        with self.assertRaisesRegex(sc.ScaffoldError, "AMBIGUOUS_INTERFACE"):
            sc.build_scaffold_contract(self._strict_spec("tokenize(value: str, *args) -> str"))

    def test_strict_contract_isolates_legacy_expression_str_inference_for_list_and_dict_returns(self):
        list_spec = self._strict_spec("parse_tokens(payload: str) -> list[str]")
        list_spec["modules"][0]["name"] = "表达式解析模块"
        list_spec["modules"][0]["responsibility"] = "解析表达式文本并返回词法列表"
        list_contract = sc.build_scaffold_contract(list_spec)
        list_export = list_contract["modules"][0]["exports"][0]
        self.assertEqual(list_export["returns"]["type"], "list[str]")
        self.assertEqual(list_export["contract_source"], "strict_spec")
        self.assertEqual(list_export["signature"], "parse_tokens(payload: str) -> list[str]")

        dict_spec = self._strict_spec("count_tokens(payload: str) -> dict[str, int]")
        dict_spec["modules"][0]["name"] = "表达式词频统计"
        dict_spec["modules"][0]["responsibility"] = "统计表达式中各项出现次数并返回字典"
        dict_contract = sc.build_scaffold_contract(dict_spec)
        dict_export = dict_contract["modules"][0]["exports"][0]
        self.assertEqual(dict_export["returns"]["type"], "dict[str, int]")
        self.assertEqual(dict_export["contract_source"], "strict_spec")
        self.assertEqual(dict_export["signature"], "count_tokens(payload: str) -> dict[str, int]")

    def test_strict_contract_rejects_untyped_expression_payload_instead_of_inferring_str(self):
        spec = self._strict_spec("parse_expr(payload: str)")
        spec["modules"][0]["name"] = "表达式解析"
        spec["modules"][0]["responsibility"] = "解析表达式文本"
        with self.assertRaisesRegex(sc.ScaffoldError, "AMBIGUOUS_INTERFACE"):
            sc.build_scaffold_contract(spec)
