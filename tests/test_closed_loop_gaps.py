"""Regression coverage for the review/repair closed-loop gaps."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ORCH = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH) not in sys.path:
    sys.path.insert(0, str(ORCH))

import agent  # noqa: E402
import codegen  # noqa: E402
import entry  # noqa: E402
import plan_adapter  # noqa: E402
import project_adapters  # noqa: E402
import project_review  # noqa: E402
import repair  # noqa: E402
import review_gate  # noqa: E402
import scaffold_contract  # noqa: E402
import stage_context  # noqa: E402
import testgen  # noqa: E402
import workbench_tacc  # noqa: E402

SPECS = ROOT / "cases" / "specs"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _module(exports, *, language="python", file_path="src/app/core.py",
            test_file="tests/test_core.py"):
    return {
        "module_id": "MOD-M-01", "task_id": "T1", "file_path": file_path,
        "import_path": "app.core", "test_file": test_file, "language": language,
        "responsibility": "核心行为", "requirement_ids": ["R-01"],
        "acceptance_ids": ["ACC-01"], "decision_ids": ["DEC-01"],
        "exports": exports, "allowed_imports": [],
    }


def _spec(module=None, **extra):
    spec = {
        "spec_id": "SPEC-CLOSED-001", "version": 1, "status": "confirmed",
        "app_type": "cli", "architecture": "分层",
        "hash": "a" * 64,
        "requirements": [{"id": "R-01", "text": "计算两个整数之和",
                          "priority": "must", "acceptance": ["输入 1 和 2 输出 3"]}],
        "decisions": [{"id": "DEC-01", "requirement_ids": ["R-01"],
                       "scope": "计算两个整数之和", "choice": "实现 add(a, b) 返回和"}],
        "acceptance": [{"id": "ACC-01", "requirement_id": "R-01",
                        "criterion": "add 返回和", "input": "add(1, 2)",
                        "expected": "3", "module_ids": ["M-01"]}],
        "delivery_contract": {
            "app_type": "cli", "interaction": "cli", "delivery": "multi_file",
            "launch": "command", "entry": "main.py",
            "offline": True, "allows_backend": False, "allows_network": False,
            "allows_external_dependencies": False, "required_artifacts": ["main.py"],
            "source": "user_requirement", "references": {"requirements": ["R-01"]},
        },
        "modules": [module or {
            "id": "M-01", "name": "加法", "responsibility": "计算两个整数之和",
            "requirement_ids": ["R-01"], "decision_ids": ["DEC-01"],
            "interfaces": [], "estimate_days": 1, "deliverable": "core.py",
            "acceptance_items": ["add 返回和"], "depends_on": [],
            "write_paths": ["src/app/core.py"], "suggested_role": "ai",
        }],
        "mapping": [{"requirement_id": "R-01", "module_ids": ["M-01"],
                     "decision_ids": ["DEC-01"]}],
    }
    spec.update(extra)
    return spec


class SignatureContractTest(unittest.TestCase):
    def setUp(self):
        self.contract = {"modules": [], "testing": {"test_dir": "tests"}}
        self.module = _module([{"name": "compute", "kind": "function",
                                "signature": "compute(left: int, right: int) -> int"}])

    def test_rejects_renamed_and_untyped_parameters(self):
        problems = codegen.validate_module_source(
            "def compute(a, b):\n    return a + b\n", self.module, self.contract)
        text = "；".join(problems)
        self.assertIn("名称应为 left", text)
        self.assertIn("声明类型应为 int", text)

    def test_rejects_changed_kind_and_default(self):
        problems = codegen.validate_module_source(
            "def compute(left: int, right: int = 0) -> int:\n    return left + right\n",
            self.module, self.contract)
        self.assertTrue(any("默认值" in item for item in problems), problems)

    def test_accepts_matching_contract(self):
        self.assertEqual([], codegen.validate_module_source(
            "def compute(left: int, right: int) -> int:\n    return left + right\n",
            self.module, self.contract))

    def test_accepts_qualified_stdlib_and_domain_pseudotype_annotations(self):
        mod = _module([
            {"name": "init_db", "kind": "function",
             "signature": "init_db(root: pathlib.Path) -> dict"},
            {"name": "tx_scope", "kind": "function",
             "signature": "tx_scope(write: bool) -> ContextManager[Tx]"},
            {"name": "manage", "kind": "function",
             "signature": "manage(tx: Tx, actor: Actor) -> dict"},
        ])
        code = (
            "from contextlib import contextmanager\n"
            "from pathlib import Path\n"
            "import sqlite3\n"
            "from typing import Any, Iterator\n"
            "def init_db(root: Path) -> dict:\n    return {}\n"
            "@contextmanager\n"
            "def tx_scope(write: bool) -> Iterator[sqlite3.Connection]:\n    yield None\n"
            "def manage(tx: sqlite3.Connection, actor: Any) -> dict:\n    return {}\n"
        )
        self.assertEqual([], codegen.validate_module_source(code, mod, self.contract))
        # Untyped parameter for a domain pseudotype must still be rejected.
        bad = code.replace("actor: Any", "actor")
        self.assertTrue(codegen.validate_module_source(bad, mod, self.contract))


class StageContextTest(unittest.TestCase):
    def test_pair_prompt_contains_requirement_acceptance_and_delivery(self):
        spec = _spec()
        scaffold = {"modules": [self._scaffold_module()], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py"}}
        _system, user = codegen.build_pair_prompt(
            {"task_id": "T1", "requirement_refs": ["R-01"], "design_refs": ["M-01"]},
            scaffold["modules"][0], scaffold, spec=spec)
        for token in ("计算两个整数之和", "add(1, 2)", "multi_file"):
            self.assertIn(token, user)

    def test_profile_echoed_contract_without_review_uses_frozen_spec_contract(self):
        spec = _spec()
        profile = {
            "app_type": "cli",
            "delivery_contract": {"app_type": "cli", "delivery": "multi_file",
                                  "entry": "main.py", "source": "reviewed_default",
                                  "reviewed": False},
        }
        contract = stage_context.delivery_contract(spec, profile)
        self.assertEqual(contract["app_type"], "cli")
        self.assertEqual(contract["delivery"], "multi_file")
        conflict = {"app_type": "cli", "delivery_contract": {"delivery": "single_file"}}
        with self.assertRaisesRegex(ValueError, "交付契约冲突"):
            stage_context.delivery_contract(spec, conflict)

    def test_missing_requirement_text_rejected_before_model_call(self):
        spec = _spec()
        spec["requirements"] = []
        spec["decisions"] = [{"id": "DEC-01", "requirement_ids": []}]
        spec["acceptance"] = []
        module = self._scaffold_module()
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py"}}
        task = {"task_id": "T1", "requirement_refs": ["R-01"], "design_refs": ["M-01"]}
        called = []
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(codegen.CodegenError) as caught:
            codegen.generate_scaffolded(
                task, tmp, lambda system, user: called.append(1) or {"code": "def add(a, b):\n    return a + b\n"},
                module, scaffold, require_test=False, write_test=False, spec=spec)
        self.assertEqual(caught.exception.reason, "MISSING_REQUIREMENT_CONTEXT")
        self.assertEqual(called, [])

    def _scaffold_module(self):
        return {
            "module_id": "MOD-M-01", "task_id": "T1", "file_path": "src/app/core.py",
            "import_path": "app.core", "test_file": "tests/test_core.py",
            "language": "python", "responsibility": "计算两个整数之和",
            "requirement_ids": ["R-01"], "acceptance_ids": ["ACC-01"],
            "exports": [{"name": "add", "kind": "function",
                         "signature": "add(a: int, b: int) -> int"}],
            "allowed_imports": [],
        }

    def test_delivery_contract_conflict_rejected(self):
        spec = _spec()
        spec["delivery_contract"] = {**spec["delivery_contract"],
                                     "offline": True, "allows_network": True}
        with self.assertRaises(ValueError):
            stage_context.delivery_contract(spec)


class AssetReviewTest(unittest.TestCase):
    def test_html_asset_is_not_sent_to_python_ast_validator(self):
        module = _module([], language="html", file_path="web/index.html", test_file="")
        module["acceptance_ids"] = []
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "web").mkdir()
            (root / "web/index.html").write_text(
                "<!doctype html><html><body><button id='inc'>+</button></body></html>\n",
                encoding="utf-8")
            report = review_gate.review_module(root, module, scaffold, task_id="T1R")
        self.assertEqual(report["status"], "passed", report)
        self.assertFalse(any(row["rule"] == "CONTRACT" for row in report["issues"]))
        self.assertEqual(report["behavior"]["status"], "not_applicable")

    def test_business_failure_blocks_even_when_structure_is_clean(self):
        module = _module([{"name": "compute", "kind": "function",
                           "signature": "compute(left: int, right: int) -> int"}])
        module["file_path"] = "src/app/core.py"
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py"}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/app").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "src/app/__init__.py").write_text("", encoding="utf-8")
            (root / "src/app/core.py").write_text(
                "def compute(left: int, right: int) -> int:\n    return left - right\n",
                encoding="utf-8")
            (root / "tests/test_core.py").write_text(
                "import unittest\nfrom app.core import compute\n"
                "class T(unittest.TestCase):\n"
                "    def test_sum(self):\n        self.assertEqual(compute(2, 3), 5)\n",
                encoding="utf-8")
            report = review_gate.review_module(root, module, scaffold, task_id="T1R",
                                               spec=_spec())
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["behavior"]["status"], "failed")
        self.assertTrue(any(row["rule"] == "BEHAVIOR-TEST" for row in report["issues"]))


class ControlledGenerationTest(unittest.TestCase):
    def test_scaffold_present_but_task_unmatched_refuses_legacy_fallback(self):
        module = _module([{"name": "add", "kind": "function",
                           "signature": "add(a: int, b: int) -> int"}])
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py"}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scaffold_contract.json").write_text(
                json.dumps(scaffold), encoding="utf-8")
            called = []
            with self.assertRaises(codegen.CodegenError) as caught:
                codegen.generate({"task_id": "UNRELATED", "name": "other",
                                  "write_paths": ["other.py"]}, root,
                                 lambda system, user: called.append(1) or {"code": "x = 1\n"})
        self.assertEqual(caught.exception.reason, "MODULE_NOT_FOUND")
        self.assertEqual(called, [])


class StaticWebContractTest(unittest.TestCase):
    def test_static_single_file_capability_and_no_forced_backend(self):
        req_root = str(ROOT / "modules" / "requirements")
        if req_root not in sys.path:
            sys.path.insert(0, req_root)
        from ideaflow.agents import MockAgent
        from ideaflow.specflow import run as run_spec

        with tempfile.TemporaryDirectory() as folder:
            result = run_spec("做一个单文件 HTML 点击计数器，双击离线运行，无后端无网络请求",
                              out_dir=folder, agent=MockAgent(), discuss=True, confirm="测试")
            spec = json.loads(json.dumps(result.spec.to_json()))
        self.assertEqual(spec["app_type"], "web")
        contract = spec["delivery_contract"]
        self.assertEqual(contract["delivery"], "single_file")
        self.assertFalse(contract["allows_backend"])
        self.assertTrue(contract["offline"])
        self.assertEqual([m["write_paths"] for m in spec["modules"]], [["index.html"]])
        self.assertEqual(project_adapters.resolve_capability(
            spec, None, require_explicit=True), "static_web")
        self.assertEqual(project_adapters.adapter_for(
            spec, None, require_explicit=True).name, "static_web")
        scaffold = scaffold_contract.build_scaffold_contract(spec)
        self.assertEqual(scaffold["assembly"]["entry_file"], "index.html")
        self.assertEqual([m["language"] for m in scaffold["modules"]], ["html"])

    def test_static_profile_rejects_backend_and_requires_browser(self):
        adapter = project_adapters.StaticWebAdapter()
        spec = _spec(acceptance=[{"id": "ACC-01", "requirement_id": "R-01",
                                  "criterion": "点击加一", "input": "点击",
                                  "expected": "显示 1", "module_ids": ["M-01"]}])
        profile = {"app_type": "web", "web": {"delivery": "single_file",
                                             "entry": "index.html",
                                             "checks": [{"id": "p", "type": "page",
                                                         "path": "/", "must_contain": ["x"],
                                                         "acceptance_ids": ["ACC-01"]}]}}
        with self.assertRaisesRegex(ValueError, "browser"):
            adapter.validate_contract(spec, profile)
        profile["web"]["checks"].append({
            "id": "b", "type": "browser", "acceptance_ids": ["ACC-01"],
            "steps": [{"action": "expect_selector", "selector": "#x"}]})
        profile["web"]["checks"].append({
            "id": "http", "type": "http", "path": "/api/x", "acceptance_ids": ["ACC-01"],
            "expect_status": 200})
        with self.assertRaisesRegex(ValueError, "不支持 http"):
            adapter.validate_contract(spec, profile)


class StaticProfileAndAcceptanceTest(unittest.TestCase):
    def test_profile_unit_test_changed_expectation_is_rejected(self):
        spec = _spec()
        profile = {
            "modules": {"M-01": {"unit_tests": [
                {"category": "normal", "name": "n", "export": "add",
                 "call": "add(1, 2)", "expect": 99, "acc": ["ACC-01"]}]}}
        }
        with self.assertRaisesRegex(ValueError, "单测预期与冻结契约不一致"):
            workbench_tacc._validate_profile_unit_tests(spec["acceptance"], profile)

    def test_plan_adapter_requires_real_spec_hash(self):
        spec = _spec()
        spec["hash"] = ""
        with self.assertRaisesRegex(ValueError, "内容哈希"):
            plan_adapter.plan_from_spec(spec)

    def test_legacy_standard_with_changed_hash_loses_compat(self):
        spec = _load(SPECS / "calculator.spec.json")
        self.assertTrue(project_adapters.is_trusted_legacy_standard(spec))
        changed = dict(spec)
        changed["architecture"] = "changed"
        changed["hash"] = "f" * 64
        self.assertFalse(project_adapters.is_trusted_legacy_standard(changed))
        self.assertEqual(project_adapters._legacy_standard_type(changed), "")

    def test_final_review_context_includes_app_type_and_delivery_contract(self):
        spec = _spec()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text("print('ok')\n", encoding="utf-8")
            context = project_review.build_context(root, spec, scaffold={})
        self.assertEqual(context["spec"]["app_type"], "cli")
        self.assertEqual(context["spec"]["delivery_contract"]["delivery"], "multi_file")
        self.assertEqual(context["delivery_contract"]["delivery"], "multi_file")


class FinalReviewRepairTest(unittest.TestCase):
    def test_final_review_blocking_finding_dispatches_repair_and_rechecks(self):
        module = _module([{"name": "add", "kind": "function",
                           "signature": "add(a: int, b: int) -> int"}])
        module["file_path"] = "src/app/core.py"
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py", "must_import_modules": ["MOD-M-01"]}}
        spec = _spec()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/app").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "src/app/__init__.py").write_text("", encoding="utf-8")
            (root / "tests/__init__.py").write_text("", encoding="utf-8")
            module_path = root / "src/app/core.py"
            module_path.write_text("def add(a: int, b: int) -> int:\n    return a - b\n",
                                   encoding="utf-8")
            (root / "tests/test_core.py").write_text(
                "import unittest\nfrom app.core import add\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
                encoding="utf-8")
            (root / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            (root / "scaffold_contract.json").write_text(json.dumps(scaffold), encoding="utf-8")
            profile = {"app_type": "cli", "modules": {"M-01": {"unit_tests": []}}}
            review_report = {
                "status": "issues_found", "verdict": "issues_found",
                "summary": "add 实现成了减法", "counts": {"blocking": 1},
                "findings": [{"severity": "blocking", "rule": "SEM-01",
                              "file": "src/app/core.py", "line": 2,
                              "evidence": "add 返回 a - b，期望 a + b",
                              "suggestion": "改为加法"}],
                "checked_acceptance": [{"acceptance_id": "ACC-01",
                                        "status": "mismatch", "evidence": "返回 -1"}],
            }
            report_path = root / "reviews/final-review.json"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(review_report), encoding="utf-8")
            summary = {**review_report, "report_path": str(report_path)}
            calls = []

            def provider(system, user, request_id=None):
                calls.append(request_id)
                self.assertIn("期望 a + b", user)
                return {"code": "def add(a: int, b: int) -> int:\n    return a + b\n",
                        "notes": "fix"}

            runtime = agent.RealtimeAgent(root, mock=False, upload_path=root / "uploaded.json")
            runtime.spec = spec
            runtime.provider = provider
            runtime._build = {"scaffold": scaffold, "profile": profile, "plan": {}}
            runtime.tasks = {}
            # Build has no plan entry; use the direct module repair fallback.
            ok = runtime._schedule_final_review_repair(summary)
            fixed = module_path.read_text(encoding="utf-8")
        self.assertTrue(ok)
        self.assertIn("a + b", fixed)
        self.assertTrue(calls)


class EntryDeliveryGateTest(unittest.TestCase):
    def test_new_spec_missing_contract_rejected_before_plan_or_model(self):
        spec = _spec()
        spec.pop("delivery_contract")
        spec["product"] = {"name": "demo"}
        called = []
        with self.assertRaisesRegex(ValueError, "交付契约"):
            plan_adapter.plan_from_spec_llm(
                spec, provider=lambda *a, **k: called.append(1) or {})
        self.assertFalse(called)
        with patch.object(entry, "validate_spec_review"):
            with self.assertRaisesRegex(ValueError, "交付契约"):
                entry.validate_imported_spec(spec)
            with self.assertRaisesRegex(ValueError, "交付契约"):
                entry.parse_start(spec, Path(tempfile.gettempdir()), "v1")

    def test_unsupported_frozen_type_rejected_at_entry_and_plan(self):
        spec = _spec()
        spec["delivery_contract"] = {
            "app_type": "gui", "delivery": "multi_file", "entry": "main.py",
            "offline": True, "allows_backend": False, "allows_network": False,
            "source": "user_requirement", "references": {"requirements": ["R-01"]},
        }
        called = []
        with self.assertRaisesRegex(ValueError, "不支持的项目类型"):
            plan_adapter.plan_from_spec_llm(
                spec, provider=lambda *a, **k: called.append(1) or {})
        self.assertFalse(called)
        with patch.object(entry, "validate_spec_review"):
            with self.assertRaisesRegex(ValueError, "不支持的项目类型"):
                entry.validate_imported_spec(spec)


class SourceBindingRestoreTest(unittest.TestCase):
    def test_restore_without_input_pin_blocks_and_drops_verification(self):
        module = _module([{"name": "add", "kind": "function",
                           "signature": "add(a: int, b: int) -> int"}])
        scaffold = {"modules": [module], "testing": {"test_dir": "tests"},
                    "assembly": {"entry_file": "main.py"}}
        spec = _spec()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            (root / "scaffold_contract.json").write_text(json.dumps(scaffold), encoding="utf-8")
            runtime = agent.RealtimeAgent(root, mock=True, upload_path=root / "uploaded.json")
            runtime.started = True
            runtime.status = "running"
            runtime.spec = spec
            runtime.plan = {"plan_id": "PLAN-1", "version": 1, "tasks": []}
            runtime.delivery_checks = {"t_acc": {"status": "passed"}}
            runtime._freeze_inputs()
            self.assertIsNotNone(runtime._input_pin)
            with patch.object(agent, "draw_graph"):
                save_id = runtime.create_save({"name": "pin"})["save_id"]
            saved_state = root / "saves" / save_id / "state.json"
            state = json.loads(saved_state.read_text(encoding="utf-8"))
            payload = state["state"] if "state" in state else state
            payload.pop("_input_pin", None)
            saved_state.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            result = runtime.load_save(save_id)
            progress = result["progress"]
            actions = [row.get("action") for row in runtime.log]
        self.assertEqual(progress["status"], "blocked")
        self.assertIsNone(progress.get("delivery_checks"))
        self.assertIn("SOURCE_BINDING_MISMATCH", progress.get("last_error") or "")
        self.assertIn("source_binding_blocked", actions)


class FinalReviewRerunTest(unittest.TestCase):
    def test_final_review_repair_triggers_new_tacc_and_review(self):
        spec = _spec()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            runtime = agent.RealtimeAgent(root, mock=False, upload_path=root / "uploaded.json")
            runtime.started = True
            runtime.auto_execute = True
            runtime.codegen = True
            runtime.spec = spec
            runtime.plan = {"plan_id": "PLAN-1", "version": 1, "tasks": []}
            runtime._build = {"scaffold": {"modules": []}, "profile": {}, "plan": {}}
            tacc_runs = []
            reviews = [
                {"status": "issues_found", "verdict": "issues_found", "summary": "缺加法",
                 "counts": {"blocking": 1}, "report_path": str(root / "missing.json")},
                {"status": "passed", "verdict": "passed", "summary": "已修复",
                 "counts": {"blocking": 0}},
            ]

            def fake_tacc(*_args, **_kwargs):
                tacc_runs.append(1)
                return {"status": "passed", "exit_code": 0,
                        "report_path": str(root / "missing_report.json")}

            def fake_review():
                return reviews[min(len(tacc_runs) - 1, len(reviews) - 1)]

            with patch.object(agent, "check_scaffold",
                              return_value={"status": "passed", "issues": []}), \
                    patch.object(agent, "probe_manifest",
                                 return_value={"status": "passed", "issues": []}), \
                    patch.object(agent, "run_t_acc", side_effect=fake_tacc), \
                    patch.object(agent.workbench_tacc, "refresh_delivery_manifest"), \
                    patch.object(agent.workbench_tacc, "mark_manifest_verified"), \
                    patch.object(runtime, "_ensure_tacc_baseline",
                                 return_value={"status": "frozen", "path": str(root / "b.json")}), \
                    patch.object(runtime, "_run_project_review", side_effect=fake_review), \
                    patch.object(runtime, "_schedule_final_review_repair",
                                 return_value=True) as repair:
                runtime._run_delivery_checks()
        self.assertEqual(repair.call_count, 1)
        self.assertEqual(len(tacc_runs), 2)
        self.assertEqual((runtime.delivery_checks or {}).get("final_review", {}).get("status"),
                         "passed")


class RunEventStreamTest(unittest.TestCase):
    def test_provider_records_model_events_and_new_run_resets_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = agent.RealtimeAgent(root, mock=True, upload_path=root / "uploaded.json")
            runtime.start({"tasks": [{
                "task_id": "T1", "name": "写代码", "deliverable": "main.py",
                "acceptance_items": ["可用"], "suggested_role": "ai", "priority": "high",
            }]}, b"{}")
            first_run = runtime.run_id
            stream = runtime.event_stream()
            self.assertEqual(stream["run_id"], first_run)
            self.assertTrue(first_run)
            runtime.reset()
            runtime.start({"tasks": [{
                "task_id": "T1", "name": "写代码", "deliverable": "main.py",
                "acceptance_items": ["可用"], "suggested_role": "ai", "priority": "high",
            }]}, b"{}")
            second_run = runtime.run_id
            self.assertNotEqual(first_run, second_run)
            self.assertEqual(runtime.event_stream()["run_id"], second_run)
            self.assertEqual(runtime.snapshot()["run_id"], second_run)
            self.assertEqual([e["seq"] for e in runtime.log],
                             list(range(1, len(runtime.log) + 1)))

            runtime.started = True
            runtime.provider = lambda system, user, request_id=None: {"ok": True}
            runtime._provider("sys", "user", request_id="codegen:T1")
            actions = [row["action"] for row in runtime.log]
            self.assertIn("model_call_started", actions)
            self.assertIn("model_call_finished", actions)
            last = runtime.model_call_log[-1]
            for key in ("call_id", "run_id", "stage", "role", "input_sha256",
                        "output_sha256", "output_chars", "status", "duration_ms"):
                self.assertIn(key, last)
            self.assertEqual(last["run_id"], second_run)


class PlanReviewToleranceTest(unittest.TestCase):
    def test_plan_review_accepts_string_and_alternate_key_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = agent.RealtimeAgent(root, mock=True, upload_path=root / "uploaded.json")
            runtime.auto_deps = True
            runtime._cli = lambda system, user, request_id=None: {
                "summary": "总体可行",
                "issues": ["补充边界用例", {"detail": "检查依赖顺序"},
                           {"message": "确认入口契约"}],
            }
            spec = {"spec_id": "SPEC-REVIEW-001", "version": 1, "modules": [],
                    "acceptance": [], "decisions": [], "mapping": []}
            plan = {"plan_id": "PLAN-1", "version": 1, "tasks": []}
            review = runtime._review(spec, plan)
        messages = [row["message"] for row in review["issues"]]
        self.assertIn("补充边界用例", messages)
        self.assertIn("检查依赖顺序", messages)
        self.assertIn("确认入口契约", messages)
        self.assertEqual(review["summary"], "总体可行")


class CanonicalCliMappingTest(unittest.TestCase):
    def test_canonical_cli_cases_preserve_inputs_and_observable_assertions(self):
        spec = _spec()
        spec["acceptance"] = [
            {
                "id": "ACC-R-01-01", "requirement_id": "R-01",
                "criterion": "正常表达式输出结果", "input": "执行 calc '2+3'",
                "expected": "输出 5，退出码 0", "module_ids": ["M-01"],
                "category_applicability": {"normal": "required",
                                           "boundary": "not_applicable",
                                           "error": "not_applicable"},
                "category_reasons": {"boundary": "非边界场景", "error": "无错误分支"},
            },
            {
                "id": "ACC-R-01-02", "requirement_id": "R-01",
                "criterion": "缺少表达式报错", "input": "执行 calc（无参数）",
                "expected": "stderr 输出含『缺少表达式』的错误提示，stdout 为空，退出码非 0",
                "module_ids": ["M-01"],
                "category_applicability": {"normal": "not_applicable",
                                           "boundary": "not_applicable",
                                           "error": "required"},
                "category_reasons": {"normal": "仅错误场景", "boundary": "无边界场景"},
            },
        ]
        cases = workbench_tacc.canonical_cli_external_cases(spec, "main.py")
        by_acc = {row["acc"]: row for row in cases}
        self.assertEqual(by_acc["ACC-R-01-01"]["execution"]["command"],
                         ["python", "main.py", "2+3"])
        self.assertEqual(by_acc["ACC-R-01-01"]["expected"],
                         {"stdout": "5", "exit_code": 0})
        self.assertEqual(by_acc["ACC-R-01-02"]["execution"]["command"],
                         ["python", "main.py"])
        self.assertEqual(by_acc["ACC-R-01-02"]["expected"],
                         {"stdout": "", "stderr_contains": "缺少表达式",
                          "exit_code_nonzero": True})
        self.assertEqual(by_acc["ACC-R-01-01"]["category"], "normal")
        self.assertEqual(by_acc["ACC-R-01-02"]["category"], "error")

    def test_browser_selector_rejects_chinese_button_text(self):
        problem = project_adapters._browser_steps_problem([
            {"action": "click", "selector": "点击加一"},
            {"action": "expect_text", "text": "1"},
        ])
        self.assertIn("CSS 选择器", problem)
        self.assertEqual(project_adapters._browser_steps_problem([
            {"action": "click", "selector": "#incrementBtn"},
            {"action": "expect_text", "text": "1"},
        ]), "")


class ProviderFailureStopTest(unittest.TestCase):
    def test_provider_failure_stops_dispatch_and_opens_gate(self):
        import model_failure
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = agent.RealtimeAgent(root, mock=False, upload_path=root / "uploaded.json")
            runtime.started = True
            runtime.auto_execute = True
            runtime.status = "running"
            runtime._build = {"scaffold": {"modules": []}, "profile": {}, "plan": {}}
            task = {"task_id": "T1", "name": "写代码", "kind": "code", "status": "running",
                    "attempts": 0, "suggested_role": "ai", "priority": 1,
                    "deliverable": "main.py", "acceptance_items": [],
                    "write_paths": ["main.py"]}
            runtime.tasks = {"T1": task}
            runtime.order = ["T1"]
            runtime._finish_task(task, {
                "command": "codegen:x", "exit_code": -1, "stdout_tail": "HTTP 401",
                "failure_kind": "provider", "failure_category": "authentication"})
            self.assertTrue(runtime.global_paused)
            self.assertEqual(task["status"], "failed")
            self.assertEqual((runtime.waiting_on or {}).get("gate_type"), "task_failed")
            actions = [row["action"] for row in runtime.log]
            self.assertIn("provider_unavailable", actions)
            runtime.model_budget = 1
            runtime.model_calls = 1
            with self.assertRaises(model_failure.ProviderUnavailable) as error:
                runtime._provider("s", "u", request_id="codegen:T1")
            self.assertEqual(error.exception.category, "budget")

    def test_validate_module_source_recognizes_class_method_exports(self):
        import codegen
        module = {
            "module_id": "MOD-M-03",
            "file_path": "app.py",
            "import_path": "app",
            "allowed_imports": [],
            "exports": [
                {"name": "ScoreStore.initialize", "kind": "class", "signature": "ScoreStore.initialize(db_path)"},
                {"name": "ScoreStore.list_scores", "kind": "class", "signature": "ScoreStore.list_scores()"},
            ],
        }
        scaffold = {"modules": [module]}
        good_code = (
            "class ScoreStore:\n"
            "    @classmethod\n"
            "    def initialize(cls, db_path):\n"
            "        return cls()\n"
            "    def list_scores(self):\n"
            "        return []\n"
        )
        self.assertEqual(codegen.validate_module_source(good_code, module, scaffold), [])
        missing_code = "class ScoreStore:\n    def list_scores(self):\n        return []\n"
        problems = codegen.validate_module_source(missing_code, module, scaffold)
        self.assertTrue(any("ScoreStore.initialize" in item for item in problems), problems)


if __name__ == "__main__":
    unittest.main()
