"""A3 端到端回归测试：AI 辅助两角色独立规格修订与复审 → 双审批 plan_approval 闭环。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import agentic_executor  # noqa: E402
import feature_spec_reviser  # noqa: E402
import scaffold_contract  # noqa: E402
import spec_gate  # noqa: E402
from project_manager import ProjectManager  # noqa: E402


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _make_confirmed_spec() -> dict:
    return json.loads((ROOT / "cases" / "specs" / "wordcount.spec.json").read_text(encoding="utf-8"))


class A3FeatureUpgradeLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ideaflow-a3-")
        self.root = Path(self.tmp.name)
        self.manager = ProjectManager(self.root / "projects", mock=True)
        created = self.manager.create("A3功能升版测试工程")
        self.pid = created["project"]["project_id"]
        self.agent = self.manager.agent

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def test_a3_independent_reviser_and_reviewer_blocks_on_blocking_issue(self):
        """独立复审发现 blocking 问题时必须阻断并返回 SPEC_APPROVAL_REQUIRED。"""
        old_spec = _make_confirmed_spec()
        items = [{"id": "FI-01", "kind": "new_feature", "title": "真实登录功能", "description": "初始管理员创建师生账号"}]

        def blocking_reviewer(sys_p, usr_p):
            return {"issues": [{"severity": "blocking", "message": "缺少密码哈希安全要求"}], "checks": {"security": False}}

        with self.assertRaises(spec_gate.SpecGateError) as ctx:
            feature_spec_reviser.revise_and_review_spec(
                old_spec, items, reviewer_provider=blocking_reviewer, feedback_id="FB-0001"
            )
        self.assertEqual(ctx.exception.code, "SPEC_APPROVAL_REQUIRED")
        self.assertEqual(ctx.exception.status, 422)

    def test_a3_new_feature_feedback_generates_reviewed_spec_v2_and_enters_plan_approval(self):
        """完整 A3 闭环：提登录新功能 → 两角色生成并复审 spec v2 → 确认后建唯一快照并进入 plan_approval 双审批。"""
        spec = _make_confirmed_spec()
        self.agent.start(spec, json.dumps(spec, ensure_ascii=False).encode("utf-8"))
        self.agent.process({"type": "human_op", "action": "approve"})
        for _ in range(50):
            running = [tid for tid, t in self.agent.tasks.items() if t["status"] == "running"]
            if not running:
                break
            for tid in running:
                self.agent.process({"type": "ai_report", "task_id": tid, "result": "done"})
        self.assertEqual(self.agent.status, "delivery_pending")

        def mock_reviser(sys_p, usr_p):
            return {
                "added_requirements": [
                    {"id": "R-02", "title": "真实登录与账号管理", "description": "初始管理员账号可创建学生和教师账号"}
                ],
                "added_modules": [
                    {"id": "m_auth", "name": "认证与账号管理", "summary": "真实登录、初始管理员、管理员创建师生账号", "requirement_ids": ["R-02"]}
                ],
                "added_acceptance": [
                    {
                        "id": "ACC-99",
                        "title": "管理员登录并创建师生账号",
                        "given": "存在初始管理员账号",
                        "when": "管理员登录后在前端创建学生和教师账号",
                        "then": "学生和教师可使用新账号成功登录",
                        "criteria": ["仅管理员可创建账号", "师生新账号可登录"],
                        "module_ids": ["m_auth"],
                        "requirement_ids": ["R-99"],
                        "source_req": "R-99",
                    }
                ],
            }

        def mock_reviewer(sys_p, usr_p):
            return {"issues": [], "checks": {"scope_clear": True, "security": True}}

        res = self.agent.start_feedback_plan(
            {"items": [{"kind": "new_feature", "title": "真实登录与管理员创建师生账号", "description": "需要初始管理员账号，仅管理员可通过前端创建学生和教师账号"}]},
            planner_provider=mock_reviser,
            reviewer_provider=mock_reviewer,
        )
        fb_id = res["feedback_id"]
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "ready"))

        detail = self.agent.get_feedback_detail(fb_id)
        draft = detail["draft"]
        self.assertEqual(draft["mode"], "feature")
        self.assertEqual(draft["proposed_spec"]["version"], spec["version"] + 1)
        self.assertIn("m_auth", draft["spec_diff"]["added_modules"])
        self.assertIn("ACC-99", draft["spec_diff"]["added_acceptance_ids"])
        self.assertTrue(len(draft["spec_diff"]["preserved_acceptance_ids"]) >= 1)
        self.assertEqual(draft["required_approvals"], ["spec_review", "plan_approval", "baseline_approval"])

        # 批准规格升版草案 -> 自动建唯一快照并进入 plan_approval 双审批
        confirm_res = self.agent.confirm_feedback(
            fb_id,
            {
                "change_id": draft["change_id"],
                "expected_feedback_revision": detail["feedback"]["revision"],
                "expected_draft_hash": draft["draft_hash"],
                "expected_workspace_hash": draft["base_revision"]["workspace_hash"],
                "expected_delivery_id": self.agent.delivery["delivery_id"],
                "idempotency_key": "idem-a3-login",
            },
            manager=self.manager,
        )
        self.assertEqual(confirm_res["status"], "preparing")
        self.assertTrue(_wait_until(
            lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "awaiting_plan_approval"
            and (self.agent.get_feedback_detail(fb_id)["transaction"] or {}).get("status") == "execution_started"
        ))

        self.assertEqual(self.agent.spec["version"], 2)
        self.assertEqual(self.agent.status, "waiting_human")
        self.assertEqual((self.agent.waiting_on or {}).get("gate_type"), "plan_approval")
        # 仅创建了 1 次 pre_repair 检查点（未重复建）
        cps = self.agent.checkpoint_store.listing(self.pid)["checkpoints"]
        pre_repairs = [c for c in cps if c.get("stage") == "pre_repair"]
        self.assertEqual(len(pre_repairs), 1)

    def test_static_asset_repair_resolves_failing_python_module_from_traceback(self):
        """静态资源任务无 test_file 时，应从 traceback 解析真实失败的 Python 模块。"""
        scaffold = {
            "modules": [
                {"module_id": "MOD-M-05", "file_path": "src/m_001/m_05.py", "test_file": "tests/test_m_05.py", "import_path": "m_001.m_05"},
                {"module_id": "MOD-M-13", "file_path": "web/style.css", "test_file": "", "import_path": "web/style.css"},
            ]
        }
        evidence = {
            "stderr_tail": 'File "tests/test_m_05.py", line 42, in test_drop\nAssertionError: mismatch',
            "stdout_tail": "",
            "command": "python -m unittest discover -s tests",
        }
        resolved = agentic_executor._resolve_repair_module_from_evidence(scaffold, evidence)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["module_id"], "MOD-M-05")

    def test_shared_upgrade_module_added_to_other_python_modules_allowed_imports(self):
        """A3 升版新增无依赖公共模块时，自动加入同工程其他 Python 模块的 allowed_imports。"""
        spec = json.loads((ROOT / "cases" / "specs" / "jiaowu.spec.json").read_text(encoding="utf-8"))
        revised, _ = feature_spec_reviser.revise_and_review_spec(
            spec,
            [{"id": "FI-01", "kind": "new_feature", "title": "新增登录认证", "description": "新增认证模块"}],
            feedback_id="FB-0009",
        )
        added_mod = revised["modules"][-1]
        self.assertTrue(added_mod.get("shared_upgrade_module"))
        scf = scaffold_contract.build_scaffold_contract(revised)
        added_mid = f"MOD-{added_mod['id']}"
        other_py = [m for m in scf["modules"] if m.get("language") == "python" and m["module_id"] != added_mid]
        self.assertTrue(other_py)
        for m in other_py:
            self.assertIn(added_mid, m["allowed_imports"])

    def test_chinese_natural_language_interfaces_normalized_and_pass_scaffold_precheck(self):
        """模型在新增模块 interfaces 写入中文路由描述时，自动归一化并通过 scaffold_contract 预检。"""
        spec = json.loads((ROOT / "cases" / "specs" / "jiaowu.spec.json").read_text(encoding="utf-8"))

        def cn_reviser(sys_p, usr_p):
            return {
                "added_requirements": [{"id": "R-99", "title": "登录", "description": "真实登录"}],
                "added_modules": [{
                    "id": "m_auth",
                    "name": "登录认证",
                    "summary": "登录与账号管理",
                    "requirement_ids": ["R-99"],
                    "interfaces": ["前端路由：/login（登录页）、/admin/accounts（账号管理页）"],
                }],
                "added_acceptance": [{
                    "id": "ACC-99",
                    "title": "登录验收",
                    "given": "初始管理员",
                    "when": "登录",
                    "then": "成功",
                    "criteria": ["成功"],
                    "module_ids": ["m_auth"],
                    "requirement_ids": ["R-99"],
                    "source_req": "R-99",
                }],
            }

        revised, _ = feature_spec_reviser.revise_and_review_spec(
            spec,
            [{"id": "FI-01", "kind": "new_feature", "title": "真实登录", "description": "初始管理员"}],
            reviser_provider=cn_reviser,
            feedback_id="FB-0010",
        )
        added = revised["modules"][-1]
        self.assertTrue(isinstance(added["interfaces"][0], dict))
        self.assertIn("->", added["interfaces"][0]["signature"])

    def test_retained_test_node_does_not_deadlock_downstream_on_spec_upgrade_or_resume(self):
        """规格升版不把无当前证据的 test 节点保留为 done，且恢复时可自愈历史遗留的无证据 done 测试节点。"""
        spec = _make_confirmed_spec()
        self.agent.start(spec, json.dumps(spec, ensure_ascii=False).encode("utf-8"))
        self.agent.process({"type": "human_op", "action": "approve"})
        for _ in range(50):
            running = [tid for tid, t in self.agent.tasks.items() if t["status"] == "running"]
            if not running:
                break
            for tid in running:
                self.agent.process({"type": "ai_report", "task_id": tid, "result": "done"})

        # 模拟历史遗留状态：T1T 为 done 但无当前证据，下游 T_NEXT 依赖 T1 处于 pending
        self.agent.status = "running"
        self.agent.global_paused = True
        self.agent.tasks["T1T"]["status"] = "done"
        self.agent.tasks["T1T"]["evidence_current"] = False
        self.agent.tasks["T1T"]["evidence"] = []
        self.agent.tasks["T_NEXT"] = {
            **self.agent.tasks["T1"],
            "task_id": "T_NEXT", "name": "下游新任务", "kind": "code",
            "status": "pending", "attempts": 0, "write_paths": ["next.py"],
        }
        self.agent.order.append("T_NEXT")
        self.agent.edges.append({"from": "T1", "to": "T_NEXT", "type": "force"})

        self.agent.resume_project()
        # T1T 已被自愈重开并重新派发（mock 模式下可能立即跑完，核验 task_reopened 事件即可）
        reopened_events = [e for e in self.agent.log if e.get("action") == "task_reopened" and e.get("object_id") == "T1T"]
        self.assertTrue(reopened_events)


if __name__ == "__main__":
    unittest.main()
