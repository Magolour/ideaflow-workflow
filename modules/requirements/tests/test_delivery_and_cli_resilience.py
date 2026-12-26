"""Regression tests for binary artifact guard, auto-open split entry, and transient CLI EOF retry."""

from __future__ import annotations

import unittest
from unittest import mock

from ideaflow.baseline import normalize_delivery_contract
from ideaflow.cli_agent import CLIAgent, CliProfile
from ideaflow.contracts import ContractError
from ideaflow.roles import SYNTHESIZER
from ideaflow.spec import Snapshot, design_problems


class DeliveryAndCliResilienceTests(unittest.TestCase):
    def test_binary_executable_artifact_rejected_in_delivery_contract(self):
        base = {
            "app_type": "web", "interaction": "web", "delivery": "multi_file",
            "launch": "file", "entry": "index.html", "allows_backend": False,
            "offline": True, "allows_network": False,
            "allows_external_dependencies": False,
            "required_artifacts": [
                "index.html",
                "仅面向 Windows 11 x64 交付的免安装本地静态服务可执行组件（.exe）及全部运行资源",
            ],
        }
        with self.assertRaises(ContractError) as raised:
            normalize_delivery_contract(base)
        self.assertEqual(raised.exception.code, "DELIVERY_CONFLICT")

    def test_design_problems_rejects_binary_module_and_accepts_split_auto_open(self):
        snapshot = Snapshot.from_json({
            "snapshot_id": "REQSET-RES-01",
            "version": 1,
            "idea": "教务演示",
            "status": "confirmed",
            "items": [{
                "id": "R-01", "type": "requirement", "name": "启动",
                "text": "一键启动后自动打开首页", "priority": "must",
                "acceptance": ["前提：无数据；操作：启动应用 → 预期：自动打开首页"],
            }],
        })
        design_bin = {
            "modules": [
                {"module_key": "launcher", "name": "launcher", "kind": "support",
                 "necessity": "启动", "source": "R-01", "responsibility": "启动",
                 "requirement_ids": ["R-01"], "write_paths": ["bin/static-host.exe"]},
                {"module_key": "ui", "name": "ui", "kind": "business",
                 "responsibility": "页面", "requirement_ids": ["R-01"],
                 "write_paths": ["index.html"]},
            ],
            "deliverables": {
                "entry": "index.html",
                "startup": {"entry_module": "launcher", "auto_open": True, "connection": "启动后打开首页"},
            },
        }
        contract = {
            "app_type": "web", "capability": "static_web", "allows_backend": False,
            "delivery": "multi_file", "launch": "file", "entry": "index.html",
        }
        issues, _ = design_problems(snapshot, design_bin, contract=contract)
        types = {row["type"] for row in issues}
        self.assertIn("DESIGN_CAPABILITY_GAP", types)
        self.assertNotIn("STARTUP_AUTO_OPEN_MISSING", types)

    def test_cli_agent_retries_transient_eof_once_when_retries_enabled(self):
        profile = CliProfile(
            command=("fake-cli",), protocol="agy-jsonl", model="test-model",
            timeout=30, retries=1, instructions="", profile_id="cli-agy-test",
        )
        agent = CLIAgent({"default": profile, SYNTHESIZER.id: profile})
        role = SYNTHESIZER
        calls = {"n": 0}

        def fake_call(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ContractError(
                    "CLI_EXIT_FAILED",
                    'group-B 的 CLI 退出码为 1：error: Eligibility check failed: Post "https://example": EOF',
                    "draft",
                )
            return '{"ok": true}', {"prompt_tokens": 10, "completion_tokens": 5}

        with mock.patch("ideaflow.cli_agent._call", side_effect=fake_call), \
                mock.patch("ideaflow.cli_agent.time.sleep") as sleeper, \
                mock.patch("ideaflow.agents.LLMAgent._postprocess", side_effect=lambda _s, _r, _c, d: d):
            result = agent.respond("draft", role, {"idea": "test"})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls["n"], 2)
        sleeper.assert_called_once()

    def test_normalize_product_preserves_engineering_tasks_across_revisions(self):
        from ideaflow.baseline import _normalize_product

        raw = {
            "goal": "教务演示",
            "target_users": ["管理员", "教师", "学生"],
            "scenarios": ["选课与录分"],
            "platform": ["本地 Web"],
            "non_goals": [],
            "launch_conditions": [],
            "engineering_tasks": [{"id": "ENG-001", "issue_id": "ISS-005", "task_type": "test"}],
            "fact_checks": [{"id": "FC-001", "status": "verified"}],
        }
        normalized = _normalize_product(raw, "教务演示")
        self.assertEqual(len(normalized.get("engineering_tasks") or []), 1)
        self.assertEqual(normalized["engineering_tasks"][0]["id"], "ENG-001")
        self.assertEqual(len(normalized.get("fact_checks") or []), 1)


if __name__ == "__main__":
    unittest.main()
