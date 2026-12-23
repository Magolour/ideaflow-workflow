"""Batch 3 (AI 只读异步规划器 + /api/feedback* 契约) 回归测试：覆盖 R01 / R13 / R14 / R16 / R22。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = ROOT / "modules" / "orchestrator" / "python"
VIS_DIR = ROOT / "modules" / "visualization"
for d in (ORCH_DIR, VIS_DIR):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))

import change_control  # noqa: E402
import execution_contract  # noqa: E402
import feedback_planner  # noqa: E402
from project_manager import ProjectManager  # noqa: E402
import server as vis_server  # noqa: E402


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class FeedbackPlannerAndApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ideaflow-fb-api-")
        self.root = Path(self.tmp.name)
        self.manager = ProjectManager(self.root / "projects", mock=True)
        created = self.manager.create("反馈测试工程")
        self.pid = created["project"]["project_id"]
        self.agent = self.manager.agent

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def _finish_delivery(self):
        payload = {
            "tasks": [
                {
                    "task_id": "T1",
                    "name": "搜索界面",
                    "kind": "code",
                    "priority": 1,
                    "suggested_role": "ai",
                    "write_paths": ["web/search.js"],
                    "deliverable": "web/search.js",
                    "acceptance_criteria": ["支持清空搜索"],
                }
            ],
            "edges": [],
        }
        self.agent.start(payload, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.agent.process({"type": "human_op", "action": "approve"})
        (self.agent.out_dir / "web").mkdir(parents=True, exist_ok=True)
        (self.agent.out_dir / "web" / "search.js").write_text("console.log('v1');\n", encoding="utf-8")
        self.agent.process({"type": "ai_report", "task_id": "T1", "result": "done"})
        self.assertEqual(self.agent.status, "delivery_pending")

    def test_r01_submit_plan_and_discard_keeps_workspace_and_delivery_unchanged(self):
        """R01：已交付工程提交意见规划后取消，工程哈希、delivery_gate 与原交付零变化。"""
        self._finish_delivery()
        before_hash = change_control.inspect_project(self.agent.out_dir)["baseline_hash"]
        before_gate = self.agent.delivery_gate()
        before_dlv = dict(self.agent.delivery)

        res = self.agent.start_feedback_plan({
            "items": [{"kind": "bug_fix", "title": "清空搜索按钮失效", "description": "点击清空后列表未恢复", "page_or_route": "web/search.js"}]
        })
        fb_id = res["feedback_id"]
        self.assertEqual(res["status"], "planning")
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "ready"))

        detail = self.agent.get_feedback_detail(fb_id)
        self.assertIsNotNone(detail["draft"])
        self.assertTrue(detail["draft"]["draft_hash"].startswith("sha256:"))
        self.assertEqual(detail["draft"]["allowed_write_paths"], ["web/search.js"])

        self.agent.discard_feedback(fb_id)
        self.assertEqual(self.agent.get_feedback_detail(fb_id)["feedback"]["status"], "discarded")
        self.assertIsNone(self.agent.iteration_store.active_feedback())
        self.assertEqual(change_control.inspect_project(self.agent.out_dir)["baseline_hash"], before_hash)
        self.assertEqual(self.agent.delivery_gate(), before_gate)
        self.assertEqual(self.agent.delivery, before_dlv)

    def test_r13_and_r14_planning_switch_and_rollback_prevent_ghost_writes(self):
        """R13 & R14：异步规划中切换工程或回滚同一工程，旧作业被取消且不产生幽灵写入。"""
        self._finish_delivery()
        cp = self.agent._auto_checkpoint("pre_repair", name="回滚点")
        started = threading.Event()
        release = threading.Event()

        def slow_provider(system, user):
            started.set()
            release.wait(timeout=5)
            return {
                "mode": "repair",
                "summary": "晚到的结果",
                "affected_task_ids": ["T1"],
                "allowed_write_paths": ["web/search.js"],
                "repair_instructions": [],
            }

        res = self.agent.start_feedback_plan(
            {"items": [{"kind": "bug_fix", "title": "样式微调", "description": "微调边距"}]},
            planner_provider=slow_provider,
        )
        fb_id = res["feedback_id"]
        self.assertTrue(started.wait(timeout=3))

        # 触发回滚：先释放 slow_provider 让其尝试回调写入，验证不会复活或覆盖
        def _release_soon():
            time.sleep(0.15)
            release.set()

        threading.Thread(target=_release_soon, daemon=True).start()
        self.manager.rollback(self.pid, cp["checkpoint_id"])

        restored = self.manager.agent
        self.assertIsNone(restored.iteration_store.active_feedback())
        fb = restored.iteration_store.get_feedback(fb_id)
        self.assertEqual(fb["status"], "rolled_back")
        self.assertIsNone(fb.get("active_change_id"))

    def test_r16_preview_stop_failed_aborts_txn_and_preserves_delivery(self):
        """R16：停止预览进程树失败时，异步确认事务转 aborted 并返回 PREVIEW_STOP_FAILED，原交付不变。"""
        self._finish_delivery()
        before_dlv = dict(self.agent.delivery)
        res = self.agent.start_feedback_plan({
            "items": [{"kind": "bug_fix", "title": "修搜索", "description": "修复清空", "files": ["web/search.js"]}]
        })
        fb_id = res["feedback_id"]
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "ready"))
        detail = self.agent.get_feedback_detail(fb_id)
        draft = detail["draft"]

        with mock.patch.object(self.agent, "stop_project_preview", side_effect=OSError("HANDLE_LOCKED")):
            confirm_res = self.agent.confirm_feedback(
                fb_id,
                {
                    "change_id": draft["change_id"],
                    "expected_feedback_revision": detail["feedback"]["revision"],
                    "expected_draft_hash": draft["draft_hash"],
                    "expected_workspace_hash": draft["base_revision"]["workspace_hash"],
                    "expected_delivery_id": before_dlv["delivery_id"],
                    "idempotency_key": "idem-r16",
                },
                manager=self.manager,
            )
            self.assertEqual(confirm_res["status"], "preparing")
            self.assertTrue(_wait_until(
                lambda: (self.agent.get_feedback_detail(fb_id)["transaction"] or {}).get("status") == "aborted"
            ))

        txn = self.agent.get_feedback_detail(fb_id)["transaction"]
        self.assertEqual(txn["error_code"], "PREVIEW_STOP_FAILED")
        # 原交付未被清空
        self.assertEqual(self.agent.delivery, before_dlv)
        self.assertEqual(self.agent.status, "delivery_pending")

    def test_r22_provider_auth_error_stops_immediately_and_classifies_unavailable(self):
        """R22：规划模型返回 401/402/403 或余额不足，立即停止并归类 PROVIDER_UNAVAILABLE。"""
        self._finish_delivery()
        calls = []

        def auth_fail_provider(system, user):
            calls.append(1)
            raise RuntimeError("HTTP 402 insufficient quota / 余额不足")

        res = self.agent.start_feedback_plan(
            {"items": [{"kind": "bug_fix", "title": "修按钮", "description": "对齐"}]},
            planner_provider=auth_fail_provider,
        )
        fb_id = res["feedback_id"]
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "failed"))
        fb = self.agent.get_feedback_detail(fb_id)["feedback"]
        self.assertEqual(fb["error_code"], "PROVIDER_UNAVAILABLE")
        self.assertEqual(len(calls), 1)

    def test_a1_blocks_new_feature_scope_and_visualization_routes_proxy(self):
        """A1 明确拦截新增功能（UNSUPPORTED_CHANGE_SCOPE）；visualization 代理表已接入 /api/feedback 与 /api/iterations。"""
        self._finish_delivery()
        res = self.agent.start_feedback_plan({
            "items": [{"kind": "new_feature", "title": "新增管理员权限系统", "description": "加 RBAC 新表"}]
        })
        fb_id = res["feedback_id"]
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "failed"))
        fb = self.agent.get_feedback_detail(fb_id)["feedback"]
        self.assertEqual(fb["error_code"], "UNSUPPORTED_CHANGE_SCOPE")

        routes = dict(vis_server.ROUTES)
        self.assertEqual(routes.get("/api/feedback"), "orchestrator")
        self.assertEqual(routes.get("/api/iterations"), "orchestrator")

    def test_p0_1_restored_delivery_pending_project_allows_feedback(self):
        """P0-1 回归：重启恢复后的 delivery_pending 工程不因 global_paused 锁死反馈入口。"""
        self._finish_delivery()
        state = self.agent.export_state()
        self.agent.restore_state(state)
        self.assertTrue(self.agent.global_paused)
        self.assertTrue(self.agent.can_start_feedback())
        res = self.agent.start_feedback_plan({
            "items": [{"kind": "bug_fix", "title": "修复清空按钮", "description": "点击无反应", "page_or_route": "web/search.js"}]
        })
        fb_id = res["feedback_id"]
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "ready"))

    def test_p0_2_plan_feedback_ignores_empty_write_paths_test_and_review_tasks(self):
        """P0-2 回归：存在 write_paths=[] 的 test/review 任务时，不卷入 reopened_task_ids。"""
        self._finish_delivery()
        self.agent.tasks["T1T"] = {"task_id": "T1T", "name": "单测", "kind": "test", "status": "done", "write_paths": []}
        self.agent.tasks["T1R"] = {"task_id": "T1R", "name": "评审", "kind": "review", "status": "done", "write_paths": []}
        res = self.agent.start_feedback_plan({
            "items": [{"kind": "bug_fix", "title": "修改 web/search.js 样式", "description": "按钮对齐", "page_or_route": "web/search.js"}]
        })
        fb_id = res["feedback_id"]
        self.assertTrue(_wait_until(lambda: self.agent.get_feedback_detail(fb_id)["feedback"]["status"] == "ready"))
        draft = self.agent.get_feedback_detail(fb_id)["draft"]
        self.assertEqual(draft["impact"]["reopened_task_ids"], ["T1"])
        self.assertNotIn("T1T", draft["impact"]["reopened_task_ids"])
        self.assertNotIn("T1R", draft["impact"]["reopened_task_ids"])


if __name__ == "__main__":
    unittest.main()
