"""Project-type boundary and provider JSON repair regressions."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules" / "orchestrator" / "python"))

import cli_provider  # noqa: E402
import project_adapters  # noqa: E402


class ProjectAdapterTest(unittest.TestCase):
    def test_cli_spec_uses_cli_adapter(self):
        spec = {
            "app_type": "cli",
            "delivery_contract": {
                "app_type": "cli", "capability": "cli", "supported": True,
                "interaction": "cli", "delivery": "multi_file", "launch": "command",
                "entry": "main.py", "offline": True, "allows_backend": False,
                "allows_network": False,
                "allows_external_dependencies": False, "required_artifacts": [],
                "source": "user_requirement", "decisions": [], "reviewed": False,
                "review_status": "not_required", "review": {},
            },
            "acceptance": [{"id": "ACC-R001-01", "input": "终端执行 calc 3 + 4",
                            "expected": "stdout 输出 7"}],
            "modules": [{"name": "计算", "responsibility": "命令行四则运算"}],
        }
        self.assertEqual(project_adapters.adapter_for(spec).name, "cli")

    def test_web_spec_uses_web_adapter_not_cli(self):
        spec = {
            "app_type": "web",
            "delivery_contract": {
                "app_type": "web", "capability": "web_service", "supported": True,
                "interaction": "web", "delivery": "service", "launch": "http",
                "entry": "main.py", "offline": False, "allows_backend": True,
                "allows_network": True,
                "allows_external_dependencies": False, "required_artifacts": [],
                "source": "user_requirement", "decisions": [], "reviewed": False,
                "review_status": "not_required", "review": {},
            },
            "acceptance": [{"id": "ACC-WEB-01", "input": "浏览器打开页面并提交表单",
                            "expected": "页面显示结果"}],
            "modules": [{"name": "页面", "responsibility": "Web 前端页面与 HTTP 接口"}],
        }
        self.assertEqual(project_adapters.adapter_for(spec).name, "web")

    def test_unfrozen_type_for_new_spec_is_rejected(self):
        spec = {"spec_id": "SPEC-NEW-001", "app_type": ""}
        with self.assertRaisesRegex(ValueError, "未冻结项目类型"):
            project_adapters.resolve_project_type(spec, require_explicit=True)

    def test_unknown_explicit_type_is_rejected(self):
        with self.assertRaises(project_adapters.UnsupportedProjectType):
            project_adapters.adapter_for({"app_type": "robot-arm"})


class ProviderJsonRepairTest(unittest.TestCase):
    def test_bad_json_retry_carries_repair_feedback(self):
        bot = object.__new__(cli_provider.OrchestratorCLIProvider)
        bot.profiles = {"spec_parse": type("P", (), {"retries": 1})()}
        prompts = []

        def fake_call(self, system, user, *, role="codegen", request_id=None):
            prompts.append(user)
            return "not json" if len(prompts) == 1 else '{"ok": true}'

        with patch.object(cli_provider.OrchestratorCLIProvider, "__call__", fake_call):
            self.assertEqual(bot.json("sys", "user", role="spec_parse"), {"ok": True})
        self.assertEqual(len(prompts), 2)
        self.assertIn("无法解析为合法 JSON 对象", prompts[1])

    def test_bad_json_keeps_raw_output_for_evidence(self):
        bot = object.__new__(cli_provider.OrchestratorCLIProvider)
        bot.profiles = {"spec_parse": type("P", (), {"retries": 0})()}
        with patch.object(cli_provider.OrchestratorCLIProvider, "__call__",
                          return_value="抱歉，我不能输出 JSON"):
            with self.assertRaises(cli_provider.CLIError) as caught:
                bot.json("sys", "user", role="spec_parse")
        self.assertEqual(caught.exception.code, "CLI_BAD_JSON")
        self.assertIn("抱歉", caught.exception.raw_output)


class WorkspacePreparationSafetyTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "main.py").write_text("print('ok')\n", encoding="utf-8")

    def test_existing_non_empty_target_is_rejected_without_deleting(self):
        adapter = project_adapters.CliAdapter()
        target = self.root / "attempts" / "attempt-01"
        target.mkdir(parents=True)
        keep = target / "keep.txt"
        keep.write_text("keep", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            adapter.prepare_workspace(self.source, target, attempt_root=self.root / "attempts")
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")

    def test_overlapping_source_and_target_are_rejected(self):
        adapter = project_adapters.WebAdapter()
        with self.assertRaises(ValueError):
            adapter.prepare_workspace(self.source, self.source)
        with self.assertRaises(ValueError):
            adapter.prepare_workspace(self.source, self.source / "nested")
        with self.assertRaises(ValueError):
            adapter.prepare_workspace(self.source, self.root)

    def test_target_outside_attempt_root_is_rejected(self):
        adapter = project_adapters.CliAdapter()
        with self.assertRaises(ValueError):
            adapter.prepare_workspace(
                self.source, self.root / "other" / "attempt-01",
                attempt_root=self.root / "attempts")

    def test_new_attempt_dir_does_not_reuse_existing(self):
        first = project_adapters.new_attempt_dir(self.root / "attempts")
        self.assertFalse(first.exists())
        first.mkdir()
        second = project_adapters.new_attempt_dir(self.root / "attempts")
        self.assertNotEqual(first, second)
        self.assertFalse(second.exists())
        adapter = project_adapters.CliAdapter()
        target = adapter.prepare_workspace(self.source, second)
        self.assertTrue((target / "main.py").is_file())

    def test_cli_empty_checks_statuses(self):
        adapter = project_adapters.CliAdapter()
        self.assertEqual(adapter.run_functional_checks(None, [])["status"], "not_run")
        session = {"exit_code": 0, "workspace": str(self.root)}
        self.assertEqual(adapter.run_functional_checks(session, [])["status"], "not_run")
        result = adapter.run_functional_checks(session, [
            {"id": "no-assert", "command": ["python", "-c", "print(1)"]},
            {"id": "bad", "command": ["python", "-c", "print(1)"], "exit_code": 0},
        ])
        self.assertEqual(result["checks"][0]["status"], "failed")
        self.assertEqual(result["checks"][1]["status"], "passed")
        self.assertEqual(result["status"], "failed")


class AcceptanceMappingGateTest(unittest.TestCase):
    def _spec(self):
        return {
            "acceptance": [{
                "id": "ACC-R001-01", "requirement_id": "R-01",
                "input": "终端执行 calc 3 + 4",
                "expected": "stdout 输出 7（整数，无小数点），退出码 0",
            }],
            "modules": [{"name": "计算", "responsibility": "命令行四则运算"}],
        }

    def _profile(self):
        return {
            "external_cases": [{
                "acc": "ACC-R001-01",
                "execution": {"command": ["python", "main.py", "3", "+", "4"]},
                "expected": {"stdout": "7\n", "exit_code": 0},
            }],
            "modules": {},
        }

    def test_valid_execution_mapping_passes(self):
        import workbench_tacc
        workbench_tacc.validate_acceptance_execution_mapping(
            self._spec(), self._profile(), "main.py")

    def test_single_string_expression_override_is_rejected(self):
        import workbench_tacc
        profile = self._profile()
        profile["external_cases"][0]["execution"]["command"] = ["python", "main.py", "2+3"]
        with self.assertRaisesRegex(ValueError, "改变了输入"):
            workbench_tacc.validate_acceptance_execution_mapping(
                self._spec(), profile, "main.py")

    def test_changed_expected_result_is_rejected(self):
        import workbench_tacc
        profile = self._profile()
        profile["external_cases"][0]["expected"]["stdout"] = "5\n"
        with self.assertRaisesRegex(ValueError, "执行预期与冻结契约不一致"):
            workbench_tacc.validate_acceptance_execution_mapping(
                self._spec(), profile, "main.py")

    def test_missing_mapping_is_reported(self):
        import workbench_tacc
        profile = self._profile()
        profile["external_cases"][0]["acc"] = "ACC-OTHER"
        with self.assertRaisesRegex(ValueError, "缺少执行映射"):
            workbench_tacc.validate_acceptance_execution_mapping(
                self._spec(), profile, "main.py")

    def test_unparseable_input_or_expected_is_rejected_not_skipped(self):
        import workbench_tacc
        spec = self._spec()
        spec["acceptance"][0]["input"] = "点击页面提交按钮"
        profile = self._profile()
        with self.assertRaisesRegex(ValueError, "无法转换为结构化执行映射"):
            workbench_tacc.validate_acceptance_execution_mapping(spec, profile, "main.py")
        spec = self._spec()
        spec["acceptance"][0]["expected"] = "页面显示提交成功"
        with self.assertRaisesRegex(ValueError, "无法转换为结构化断言"):
            workbench_tacc.validate_acceptance_execution_mapping(spec, profile, "main.py")

    def test_unparseable_execution_command_is_rejected(self):
        import workbench_tacc
        profile = self._profile()
        profile["external_cases"][0]["execution"]["command"] = "python main.py 3 + 4"
        with self.assertRaisesRegex(ValueError, "无法解析为参数数组"):
            workbench_tacc.validate_acceptance_execution_mapping(
                self._spec(), profile, "main.py")


if __name__ == "__main__":
    unittest.main()
