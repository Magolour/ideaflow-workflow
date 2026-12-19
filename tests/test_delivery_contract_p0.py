"""P0 closed-loop contract regressions: delivery, design propagation, prompts/categories."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQ = ROOT / "modules" / "requirements"
ORCH = ROOT / "modules" / "orchestrator" / "python"
for path in (str(ROOT), str(REQ), str(ORCH), str(ROOT / "scripts"), str(ROOT / "tests")):
    if path not in sys.path:
        sys.path.insert(0, path)

from ideaflow.agents import MockAgent  # noqa: E402
from ideaflow.baseline import (  # noqa: E402
    normalize_baseline_output, normalize_delivery_contract, mock_baseline_output,
    validate_frozen_delivery_contract,
)
from ideaflow.contracts import ContractError  # noqa: E402
from ideaflow.drafts import run_groups  # noqa: E402
from ideaflow.reviews import review_all  # noqa: E402
from ideaflow.snapshot import Snapshot, build  # noqa: E402
from ideaflow.spec import (  # noqa: E402
    acceptance_contract_rows, build_spec, frozen_delivery_contract,
)
from ideaflow.specflow import run as run_spec  # noqa: E402

import project_adapters  # noqa: E402
import scaffold_contract  # noqa: E402
import stage_context  # noqa: E402
import testgen  # noqa: E402
import web_project  # noqa: E402
import workbench_tacc  # noqa: E402


def _valid_cli_contract(**overrides):
    contract = {
        "app_type": "cli", "capability": "cli", "supported": True,
        "interaction": "cli", "delivery": "multi_file", "entry": "main.py",
        "start": "", "launch": "command", "offline": True,
        "allows_backend": False, "allows_network": False,
        "allows_external_dependencies": False, "required_artifacts": [],
        "user_io": {}, "error_semantics": "", "references": {},
        "source": "user_requirement", "decisions": [], "reviewed": False,
        "review_status": "not_required", "review": {},
    }
    contract.update(overrides)
    return contract


class DeliveryContractP0Test(unittest.TestCase):
    def test_unsupported_explicit_types_are_preserved_not_cli(self):
        for declared in ("gui", "library", "mobile"):
            with self.subTest(declared=declared):
                contract = normalize_delivery_contract(
                    {"app_type": declared}, idea="做一个工具", platform=[])
                self.assertEqual(contract["app_type"], declared)
                self.assertFalse(contract["supported"])
                self.assertEqual(contract["capability"], "unsupported")
                self.assertNotEqual(contract["app_type"], "cli")
                frozen = stage_context.delivery_contract({"app_type": declared}, None)
                self.assertEqual(frozen["app_type"], declared)
                self.assertFalse(frozen["supported"])
                with self.assertRaises(stage_context.ContextError):
                    stage_context.validate_task_context({
                        "requirements": [{"id": "R-01", "text": "x"}],
                        "delivery_contract": frozen, "module": {}, "task": {"write_paths": ["a"]},
                        "acceptance": [], "design_decisions": [],
                    })
                with self.assertRaises(project_adapters.UnsupportedProjectType):
                    project_adapters.adapter_for({"app_type": declared})

    def test_strict_bool_and_unknown_enum_not_coerced(self):
        with self.assertRaises(ContractError):
            normalize_delivery_contract({"offline": "false"}, idea="网页工具", platform=[])
        with self.assertRaises(ContractError):
            normalize_delivery_contract({"allows_backend": "false"}, idea="网页工具", platform=[])
        with self.assertRaises(ContractError):
            normalize_delivery_contract({"app_type": "web", "delivery": "weird"},
                                        idea="网页工具", platform=[])
        spec = {"spec_id": "SPEC-X", "app_type": "cli",
                "delivery_contract": _valid_cli_contract(offline="false")}
        with self.assertRaisesRegex(ValueError, "布尔值"):
            stage_context.delivery_contract(spec)
        with self.assertRaisesRegex(ValueError, "delivery"):
            stage_context.delivery_contract({
                "app_type": "cli",
                "delivery_contract": _valid_cli_contract(delivery="weird")})

    def test_offline_is_distinct_from_single_file_and_no_backend(self):
        base = {
            "app_type": "web", "interaction": "web", "entry": "main.py",
            "launch": "http", "allows_external_dependencies": False,
            "required_artifacts": [],
        }
        service = normalize_delivery_contract(
            {**base, "delivery": "service", "allows_backend": True,
             "offline": True, "allows_network": False},
            idea="做一个网页记账应用，离线运行", platform=["浏览器网页"])
        self.assertEqual(service["app_type"], "web")
        self.assertEqual(service["delivery"], "service")
        self.assertTrue(service["offline"])
        self.assertTrue(service["allows_backend"])
        self.assertFalse(service["allows_network"])
        self.assertEqual(service["capability"], "web_service")

        static_multi = normalize_delivery_contract(
            {**base, "entry": "index.html", "launch": "file", "delivery": "multi_file",
             "allows_backend": False, "offline": True, "allows_network": False},
            idea="做一个多文件网页展示，无后端，可离线打开", platform=["浏览器网页"])
        self.assertEqual(static_multi["app_type"], "web")
        self.assertEqual(static_multi["delivery"], "multi_file")
        self.assertFalse(static_multi["allows_backend"])
        self.assertTrue(static_multi["offline"])
        self.assertEqual(static_multi["capability"], "static_web")
        self.assertEqual(static_multi["launch"], "file")

        single = normalize_delivery_contract(
            {**base, "entry": "index.html", "launch": "file", "delivery": "single_file",
             "allows_backend": False, "offline": True, "allows_network": False,
             "required_artifacts": ["index.html"]},
            idea="做一个单文件 HTML 页面，无后端，离线运行", platform=["浏览器网页"])
        self.assertEqual(single["delivery"], "single_file")
        self.assertTrue(single["offline"])
        self.assertFalse(single["allows_backend"])
        self.assertEqual(single["required_artifacts"], [single["entry"]])

        with self.assertRaises(ContractError) as caught:
            normalize_delivery_contract(None, idea="做一个普通工具", platform=[])
        self.assertEqual(caught.exception.code, "MISSING_DELIVERY_FIELD")

    def test_reviewed_default_requires_itemized_decisions_and_current_review(self):
        fields = {"app_type": "cli", "interaction": "cli", "delivery": "multi_file",
                  "launch": "command", "entry": "main.py", "allows_backend": False,
                  "offline": True, "allows_network": False,
                  "allows_external_dependencies": False, "required_artifacts": []}
        contract = normalize_delivery_contract(
            {**fields, "source": "reviewed_default",
             "decisions": [{"field": key, "source": "reviewed_default",
                            "reason": "协调者选择默认值"}
                           for key in fields]},
            idea="做一个普通工具", platform=[])
        self.assertEqual(contract["source"], "reviewed_default")
        self.assertFalse(contract["reviewed"])
        self.assertEqual(contract["review_status"], "pending_review")
        entries = {row["field"]: row for row in contract["decisions"]}
        self.assertIn("app_type", entries)
        self.assertTrue(any(row["source"] == "reviewed_default" and row["reason"]
                            for row in contract["decisions"]))

        raw = mock_baseline_output("做一个普通工具", [])
        baseline = normalize_baseline_output(raw, idea="做一个普通工具", constraints=[])
        baseline.reviews.clear()
        gate = baseline.evaluate_gate()
        delivery_check = next(row for row in gate["checks"]
                              if row["key"] == "delivery_contract_reviewed")
        self.assertFalse(delivery_check["passed"])
        for req in baseline.requirements:
            req["exceptions"] = req["exceptions"] or ["异常输入给出提示"]
            req["acceptance"] = ["输入：示例 → 预期：输出可见结果"]
        baseline.add_reviews_for_all(round_no=1)
        gate = baseline.evaluate_gate()
        delivery_check = next(row for row in gate["checks"]
                              if row["key"] == "delivery_contract_reviewed")
        self.assertTrue(delivery_check["passed"], gate["checks"])
        baseline.publish()
        snapshot = baseline.to_snapshot("做一个普通工具").confirm("agent_cOnsensus")
        frozen = frozen_delivery_contract(snapshot)
        self.assertTrue(frozen["reviewed"])
        self.assertEqual(frozen["review"]["baseline_version"], baseline.version)
        self.assertTrue(frozen["review"]["reviewed_by"])
        forged = copy.deepcopy(frozen)
        forged.pop("review", None)
        forged["reviewed"] = False
        with self.assertRaises(ContractError) as caught:
            validate_frozen_delivery_contract(forged)
        self.assertEqual(caught.exception.code, "UNREVIEWED_DELIVERY_CONTRACT")

    def test_missing_delivery_contract_after_freeze_is_rejected(self):
        snapshot = Snapshot(snapshot_id="S", version=1, status="confirmed",
                            items=[], raw_text="做一个命令行工具", product={"platform": ["命令行终端"]})
        with self.assertRaises(ContractError) as caught:
            frozen_delivery_contract(snapshot)
        self.assertEqual(caught.exception.code, "MISSING_DELIVERY_CONTRACT")
        with self.assertRaisesRegex(ValueError, "缺少冻结的交付契约"):
            stage_context.delivery_contract({
                "spec_id": "SPEC-NEW-001", "app_type": "cli", "modules": []}, None)
        spec = json.loads((ROOT / "cases/specs/calculator.spec.json").read_text(encoding="utf-8"))
        spec["app_type"] = "cli"
        with self.assertRaisesRegex(scaffold_contract.ScaffoldError, "MISSING_DELIVERY_CONTRACT"):
            scaffold_contract.build_scaffold_contract(spec)
        standard = json.loads((ROOT / "cases/specs/calculator.standard.spec.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(project_adapters.resolve_capability(
            standard, None, require_explicit=True), "cli")


class SpecDesignPropagationP0Test(unittest.TestCase):
    def test_static_web_architecture_and_logical_units_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_spec("做一个单文件 HTML 点击计数器，双击离线运行，无后端无网络请求",
                              out_dir=folder, agent=MockAgent(), discuss=True, confirm="测试")
            spec = result.spec
        self.assertEqual(spec.app_type, "web")
        self.assertNotIn("HTTP", spec.architecture)
        self.assertNotIn("后端 +", spec.architecture)
        self.assertEqual([m["write_paths"] for m in spec.modules], [["index.html"]])
        module = spec.modules[0]
        self.assertTrue(module.get("logical_units"))
        self.assertTrue(any(unit.get("responsibility") for unit in module["logical_units"]))
        self.assertNotIn("完成全部交互", module["responsibility"])
        self.assertTrue(spec.mapping)
        self.assertTrue(all(row["module_ids"] == ["M-01"] for row in spec.mapping))
        self.assertTrue(spec.delivery_contract["reviewed"] in {True, False})
        self.assertTrue(spec.non_goals or spec.not_adopted or spec.constraints)

    def test_service_web_does_not_hardcode_form_list_layout(self):
        with tempfile.TemporaryDirectory() as folder:
            result = run_spec("做一个浏览器记账网页，记录支出并查看汇总",
                              out_dir=folder, agent=MockAgent(), discuss=True, confirm="测试")
            spec = result.spec
        texts = " ".join(str(m.get("responsibility") or "") for m in spec.modules)
        self.assertNotIn("表单、输入控件、结果列表", texts)
        self.assertNotIn("提供包含表单", texts)
        technical = [m for m in spec.modules if m["name"].startswith("Web ")]
        self.assertTrue(technical)
        for module in technical:
            self.assertIn("已审查需求", module["responsibility"])

    def test_feature_path_preserves_non_goals_not_adopted_constraints_and_selection(self):
        snapshot = build("做一个命令行加法工具。支持输入两个整数求和。",
                         constraints=["首版不做在线同步"]).confirm("测试")
        contract = _valid_cli_contract(
            decisions=[
                {"field": "app_type", "value": "cli", "source": "user_requirement", "reason": "命令行"},
                {"field": "delivery", "value": "multi_file", "source": "user_requirement", "reason": "多文件"},
                {"field": "entry", "value": "main.py", "source": "user_requirement", "reason": "入口"},
                {"field": "offline", "value": True, "source": "user_requirement", "reason": "离线"},
                {"field": "allows_backend", "value": False, "source": "user_requirement", "reason": "无后端"},
                {"field": "allows_network", "value": False, "source": "user_requirement", "reason": "无网络"},
            ])
        snapshot.product = {
            "delivery_contract": contract,
            "non_goals": [{"item": "在线同步", "reason": "首版不做"}],
            "history_suggestions": [{"kind": "suggestion", "text": "云同步",
                                     "outcome": "not_adopted", "reason": "超出首版"}],
        }
        drafts = run_groups(snapshot)
        features = {"features": [{
            "id": "F-01", "name": "输入加法", "description": "输入两个整数并求和",
            "source_refs": [snapshot.requirements[0]["id"]], "inferred": False,
            "priority": "high",
        }]}
        spec = build_spec(snapshot, drafts, review_all(snapshot, drafts), features=features)
        self.assertTrue(any(row["item"] == "在线同步" for row in spec.non_goals))
        self.assertTrue(any(row.get("scope") == "云同步" for row in spec.not_adopted))
        self.assertTrue(any("不做" in item or "在线同步" in item for item in spec.constraints))
        base_choices = [drafts["A"].decision_for(row["id"])["choice"]
                        for row in snapshot.requirements]
        self.assertIn(spec.modules[0]["responsibility"], base_choices)
        self.assertIn(spec.modules[0]["responsibility"], spec.decisions[0]["choice"])

    def test_frozen_snapshot_without_mapped_acceptance_does_not_fabricate_fallback(self):
        snapshot = build("做一个命令行工具").confirm("测试")
        snapshot.product = {"delivery_contract": _valid_cli_contract()}
        drafts = run_groups(snapshot)
        features = {"features": [
            {"id": f"F-{index}", "name": f"功能{index}", "description": "描述",
             "source_refs": ["CLM-999"], "inferred": True, "priority": "high"}
            for index in range(1, 4)
        ]}
        with self.assertRaises(ContractError) as caught:
            build_spec(snapshot, drafts, review_all(snapshot, drafts), features=features)
        self.assertEqual(caught.exception.code, "FROZEN_ACCEPTANCE_MISSING")

    def test_acceptance_contract_preserves_preconditions_errors_states(self):
        snapshot = build("做一个命令行工具").confirm("测试")
        item = {
            "id": "R-01", "text": "提交记录", "acceptance": ["输入：提交 abc → 预期：显示 abc"],
            "preconditions": ["已登录"], "exceptions": ["内容为空时报错"],
            "state_changes": ["新增一条记录"],
            "category_applicability": {"normal": "required", "boundary": "not_applicable",
                                       "error": "not_applicable"},
            "category_reasons": {"boundary": "无边界输入", "error": "无错误分支"},
        }
        row = acceptance_contract_rows(item, ["M-01"], snapshot)[0]
        self.assertEqual(row["preconditions"], ["已登录"])
        self.assertEqual(row["errors"], ["内容为空时报错"])
        self.assertEqual(row["state_changes"], ["新增一条记录"])
        self.assertEqual(row["category_applicability"]["boundary"], "not_applicable")


class CategoryApplicabilityP0Test(unittest.TestCase):
    def _spec(self, **row_extra):
        row = {"id": "ACC-01", "requirement_id": "R-01", "criterion": "normal only",
               "input": "输入 a", "expected": "输出 b", "verify": "test",
               "module_ids": ["M-01"], "required_categories": ["normal"],
               "category_reasons": {"boundary": "无边界分支", "error": "无错误分支"}}
        row.update(row_extra)
        return {
            "spec_id": "SPEC-CAT-001", "version": 1, "app_type": "web_service",
            "acceptance": [row],
            "modules": [{"id": "M-01", "name": "核心", "responsibility": "处理",
                         "requirement_ids": ["R-01"], "decision_ids": [],
                         "interfaces": [], "estimate_days": 1, "deliverable": "core",
                         "acceptance_items": ["输出 b"], "depends_on": [],
                         "write_paths": ["core.py"], "suggested_role": "ai"}],
        }

    def test_case_mapping_and_coverage_use_applicable_categories(self):
        spec = self._spec()
        self.assertEqual(testgen.acceptance_categories(spec["acceptance"][0]), ("normal",))
        scaffold = {"modules": [{"module_id": "MOD-M-01", "file_path": "core.py",
                                 "import_path": "core", "test_file": "tests/test_core.py",
                                 "language": "python", "exports": [], "allowed_imports": []}]}
        entries = testgen.case_mapping_entries(
            spec, scaffold, {},
            external_cases=[{"acc": "ACC-01", "category": "normal",
                             "test_ref": "web:normal", "executor": "page",
                             "execution": {"path": "/"}, "expected": {"contains": ["b"]}}])
        self.assertEqual([row["category"] for row in entries], ["normal"])
        from tacc.coverage import evaluate
        results = [{"case_id": entries[0]["case_id"], "status": "passed",
                    "exec_complete": True, "resolved_test_ids": ["web:normal"]}]
        coverage = evaluate(entries, results, required=["ACC-01"], core=["ACC-01"],
                            categories_by_acceptance={"ACC-01": ("normal",)})
        self.assertEqual(coverage["missing_scenarios"], [])
        with self.assertRaisesRegex(testgen.TestgenError, "CATEGORY_REASON_MISSING"):
            testgen.acceptance_categories({
                "id": "ACC-01", "required_categories": ["normal"]})

    def test_web_profile_respects_applicability_and_rejects_changed_assertion(self):
        spec = self._spec()
        profile = {
            "app_type": "web", "web": {
                "start_command": ["python", "main.py"], "health_path": "/health",
                "health_expect": {"status": 200}, "delivery": "service",
                "backend": {"module": "M-01", "function": "handle_request"},
                "checks": [{
                    "id": "c1", "type": "browser", "path": "/", "acceptance_ids": ["ACC-01"],
                    "category": "normal", "steps": [{"action": "expect_text", "text": "输出 b"}],
                }],
            },
            "modules": {},
        }
        spec_web = copy.deepcopy(spec)
        spec_web["app_type"] = "web"
        spec_web["delivery_contract"] = {
            "app_type": "web", "capability": "web_service", "supported": True,
            "interaction": "web", "delivery": "service", "entry": "main.py",
            "start": "", "launch": "http", "offline": False,
            "allows_backend": True, "allows_network": True,
            "allows_external_dependencies": False, "required_artifacts": [],
            "source": "user_requirement", "decisions": [], "reviewed": False,
            "review_status": "not_required", "review": {},
        }
        scaffold = {"modules": [
            {"module_id": "MOD-M-01", "language": "python", "file_path": "core.py",
             "exports": [{"name": "handle_request", "kind": "function",
                          "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]"}],
             "test_file": "tests/test_core.py", "allowed_imports": []},
            {"module_id": "MOD-M-02", "language": "html", "file_path": "web/index.html",
             "exports": [], "test_file": "", "allowed_imports": []},
            {"module_id": "MOD-M-03", "language": "javascript", "file_path": "web/app.js",
             "exports": [], "test_file": "", "allowed_imports": []},
        ]}
        spec_web["modules"][0]["write_paths"] = ["core.py"]
        spec_web["modules"][0]["interfaces"] = [{
            "name": "handle_request",
            "signature": "handle_request(method: str, path: str, payload: dict) -> tuple[int, dict]",
            "input_contract": "请求", "output_contract": "响应", "errors": [], "caller": "入口",
        }]
        spec_web["modules"].extend([
            {"id": "M-02", "name": "页面", "responsibility": "页面", "requirement_ids": ["R-01"],
             "decision_ids": [], "interfaces": [], "estimate_days": 1, "deliverable": "index",
             "acceptance_items": [], "depends_on": [], "write_paths": ["web/index.html"],
             "suggested_role": "ai"},
            {"id": "M-03", "name": "脚本", "responsibility": "脚本", "requirement_ids": ["R-01"],
             "decision_ids": [], "interfaces": [], "estimate_days": 1, "deliverable": "app.js",
             "acceptance_items": [], "depends_on": [], "write_paths": ["web/app.js"],
             "suggested_role": "ai"},
        ])
        # page/browser only normal check must pass applicability (other categories waived with reasons)
        web_project.validate_web_profile(spec_web, profile, scaffold)
        bad_category = copy.deepcopy(profile)
        bad_category["web"]["checks"][0]["category"] = "boundary"
        with self.assertRaisesRegex(web_project.WebProjectError, "WEB_CATEGORY_NOT_APPLICABLE"):
            web_project.validate_web_profile(spec_web, bad_category, scaffold)
        bad_assertion = copy.deepcopy(profile)
        bad_assertion["web"]["checks"][0]["steps"] = [{"action": "expect_text", "text": "篡改结果"}]
        with self.assertRaisesRegex(web_project.WebProjectError, "WEB_ASSERTION_MISMATCH"):
            web_project.validate_web_profile(spec_web, bad_assertion, scaffold)


class PromptSplitAndContextP0Test(unittest.TestCase):
    def test_profile_prompts_split_cli_rules(self):
        cli_prompt = workbench_tacc._CLI_PROFILE_SYSTEM_PROMPT
        web_prompt = workbench_tacc._WEB_PROFILE_SYSTEM_PROMPT
        static_prompt = workbench_tacc._STATIC_WEB_PROFILE_SYSTEM_PROMPT
        self.assertIn("cli.steps", cli_prompt)
        self.assertNotIn("cli.steps", web_prompt)
        self.assertNotIn("cli.render", web_prompt)
        self.assertNotIn("cli.exceptions", web_prompt)
        self.assertNotIn("cli.steps", static_prompt)
        self.assertNotIn("python main.py", web_prompt)
        self.assertNotIn("python main.py", static_prompt)
        self.assertIn("适用", web_prompt)
        self.assertIn("file://", static_prompt)
        self.assertNotIn("cli.steps", workbench_tacc._COMMON_PROFILE_PROTOCOL)

    def test_codegen_context_rejects_missing_acceptance_before_call(self):
        import codegen
        spec = {
            "spec_id": "SPEC-CTX-001", "version": 1, "app_type": "cli",
            "requirements": [{"id": "R-01", "text": "计算两个整数之和"}],
            "decisions": [{"id": "DEC-01", "requirement_ids": ["R-01"],
                           "scope": "求和", "choice": "实现 add"}],
            "acceptance": [],
            "delivery_contract": _valid_cli_contract(),
        }
        module = {
            "module_id": "MOD-M-01", "task_id": "T1", "file_path": "core.py",
            "import_path": "core", "test_file": "tests/test_core.py", "language": "python",
            "responsibility": "求和", "requirement_ids": ["R-01"],
            "acceptance_ids": ["ACC-01"], "decision_ids": ["DEC-01"],
            "exports": [{"name": "add", "kind": "function",
                         "signature": "add(a: int, b: int) -> int"}],
            "allowed_imports": [],
        }
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py"}}
        called = []
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(codegen.CodegenError) as caught:
                codegen.generate_scaffolded(
                    {"task_id": "T1", "requirement_refs": ["R-01"],
                     "design_refs": ["M-01"], "write_paths": ["core.py"]},
                    tmp, lambda system, user: called.append(1) or {"code": "def add(a: int, b: int) -> int:\n    return a + b\n"},
                    module, scaffold, require_test=False, write_test=False, spec=spec)
        self.assertEqual(caught.exception.reason, "MISSING_ACCEPTANCE_CONTEXT")
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
