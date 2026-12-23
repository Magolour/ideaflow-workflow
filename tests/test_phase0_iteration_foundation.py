"""Phase 0 变更控制底座回归测试（覆盖 R02 / R07 / R15 / R20 / R23 / R25 / R27 与统一准入）。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = ROOT / "modules" / "orchestrator" / "python"
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import agent as agent_mod  # noqa: E402
import change_control  # noqa: E402
import delivery_files  # noqa: E402
import execution_contract  # noqa: E402
from iteration_store import IterationStore  # noqa: E402
from project_manager import ProjectConflict, ProjectManager  # noqa: E402


def _make_sample_tasks():
    return {
        "tasks": [
            {
                "task_id": "T1",
                "name": "核心模块",
                "kind": "code",
                "priority": 1,
                "suggested_role": "ai",
                "write_paths": ["src/core.py"],
                "deliverable": "src/core.py",
                "acceptance_criteria": ["核心功能通过"],
            }
        ],
        "edges": [],
    }


class Phase0IterationFoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ideaflow-phase0-")
        self.root = Path(self.tmp.name)
        self.manager = ProjectManager(
            self.root / "projects",
            mock=True,
        )
        created = self.manager.create("测试工程")
        self.pid = created["project"]["project_id"]
        self.agent = self.manager.agent

    def tearDown(self):
        self.manager.close()
        self.tmp.cleanup()

    def _finish_initial_delivery(self):
        payload = _make_sample_tasks()
        self.agent.start(payload, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.agent.process({"type": "human_op", "action": "approve"})
        (self.agent.out_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.agent.out_dir / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.agent.process({"type": "ai_report", "task_id": "T1", "result": "done"})
        self.assertEqual(self.agent.status, "delivery_pending")
        self.assertIsNotNone(self.agent.delivery)

    def test_r02_iteration_control_outside_workspace_zero_pollution(self):
        """R02：写入反馈、草案、事务与交付历史，零污染 workspace 哈希、G1 与 ZIP。"""
        self._finish_initial_delivery()
        before_files = execution_contract.workspace_files(self.agent.out_dir)
        before_hash = change_control.inspect_project(self.agent.out_dir)["baseline_hash"]

        store = self.agent.iteration_store
        self.assertFalse(store.root.is_relative_to(self.agent.out_dir))

        fb = store.create_feedback(items=[{"id": "FI-01", "kind": "bug_fix", "title": "修按钮"}])
        store.save_draft({"change_id": "CR-test01", "feedback_id": fb["feedback_id"], "status": "ready"})
        txn = store.create_transaction("idem-r02", "CR-test01", feedback_id=fb["feedback_id"])
        store.update_transaction(txn["txn_id"], "aborted", reason="test")
        store.append_audit("test_event", {"ok": True})

        after_files = execution_contract.workspace_files(self.agent.out_dir)
        after_hash = change_control.inspect_project(self.agent.out_dir)["baseline_hash"]
        self.assertEqual(before_files, after_files)
        self.assertEqual(before_hash, after_hash)
        # 确认 iteration-control 目录不在 workspace 下，也不进入成品文件列表
        for rel in after_files:
            self.assertFalse(rel.startswith("iteration-control"))
            self.assertFalse(rel.startswith("feedback"))
        self.assertFalse(delivery_files.is_allowed_product_file("iteration-control/ledger.json", {}))

    def test_r07_archive_terminal_repair_tasks_preserves_unresolved_gates(self):
        """R07：归档已终态 FR-R*/T-ACC-R*，同步清理 tasks/order/layers/edges，不删未决门禁任务。"""
        self._finish_initial_delivery()
        self.agent.tasks["FR-R1"] = {
            "task_id": "FR-R1",
            "name": "最终评审返修 1",
            "kind": "assembly",
            "status": "done",
        }
        self.agent.tasks["T-ACC-R1"] = {
            "task_id": "T-ACC-R1",
            "name": "T-ACC 返修 1",
            "kind": "assembly",
            "status": "failed",
        }
        self.agent.order.extend(["FR-R1", "T-ACC-R1"])
        self.agent.layers.append(["FR-R1", "T-ACC-R1"])
        self.agent.edges.append({"from": "T1", "to": "FR-R1", "type": "repair"})
        self.agent.pending_gates.append({"gate_type": "task_failed", "object_id": "T-ACC-R1"})

        prev_iter = self.agent.iteration_id
        next_iter = self.agent.begin_iteration(phase="executing")

        self.assertNotEqual(prev_iter, next_iter)
        self.assertNotIn("FR-R1", self.agent.tasks)
        self.assertNotIn("FR-R1", self.agent.order)
        self.assertFalse(any("FR-R1" in layer for layer in self.agent.layers))
        self.assertFalse(any(e["to"] == "FR-R1" for e in self.agent.edges))
        # 未解决的失败门禁任务不得被删除
        self.assertIn("T-ACC-R1", self.agent.tasks)
        # R27/B6：iteration_start_seq 必须等于开启前的 self.seq + 1
        self.assertEqual(self.agent.iteration_start_seq, self.agent.seq + 1)
        # 归档文件中保留了 FR-R1
        archived = json.loads((self.agent.iteration_store.root / "iterations" / f"{prev_iter}.json").read_text(encoding="utf-8"))
        self.assertIn("FR-R1", archived["repair_tasks"])

    def test_r15_and_r23_idempotency_and_exclusive_operation_no_deadlock(self):
        """R15 & R23：同 idempotency_key 幂等返回；并发独占写操作立刻 409 且无死锁。"""
        store = self.agent.iteration_store
        t1 = store.create_transaction("idem-key-1", "CR-001", feedback_id="FB-0001")
        t2 = store.create_transaction("idem-key-1", "CR-001", feedback_id="FB-0001")
        self.assertEqual(t1["txn_id"], t2["txn_id"])
        with self.assertRaises(ValueError):
            store.create_transaction("idem-key-1", "CR-OTHER")

        entered = threading.Event()
        release = threading.Event()
        conflict_codes = []

        def holder():
            with self.manager.exclusive_operation("feedback_confirm", self.pid):
                entered.set()
                release.wait(timeout=5)

        th = threading.Thread(target=holder)
        th.start()
        self.assertTrue(entered.wait(timeout=2))
        try:
            with self.assertRaises(ProjectConflict) as ctx:
                with self.manager.exclusive_operation("rollback", self.pid):
                    pass
            conflict_codes.append(ctx.exception.code)
            # 持有独占操作期间，读取 manager.lock（如 context()）不应被阻塞死锁
            ctx_info = self.manager.context()
            self.assertEqual(ctx_info["active_project_id"], self.pid)
        finally:
            release.set()
            th.join(timeout=5)

        self.assertEqual(conflict_codes, ["CHANGE_WRITER_ACTIVE"])
        self.assertFalse(th.is_alive())

    def test_r20_and_r27_rollback_archives_evidence_and_preserves_monotonic_delivery_seq(self):
        """R20 & R27：回滚前归档 T-ACC 证据，回滚后旧草案标 stale、活跃索引释放、delivery_seq 单调递增。"""
        self._finish_initial_delivery()
        first_dlv = self.agent.delivery["delivery_id"]
        self.assertEqual(first_dlv, "DLV-0001")

        # 创建回滚目标检查点（并验证 _auto_checkpoint 返回含 txn_id 的完整元数据）
        cp = self.agent._auto_checkpoint("pre_repair", name="迭代前快照", txn_id="TXN-demo01")
        self.assertIsNotNone(cp)
        self.assertEqual(cp["txn_id"], "TXN-demo01")
        found = self.agent.checkpoint_store.find_by_txn(self.pid, "TXN-demo01")
        self.assertIsNotNone(found)
        self.assertEqual(found["checkpoint_id"], cp["checkpoint_id"])

        # 模拟回滚前在 workspace-tacc-control 下有验收报告、活跃反馈与未消费草案
        tacc_dir = self.manager.store.directory(self.pid) / "workspace-tacc-control" / "attempts" / "att-1"
        tacc_dir.mkdir(parents=True, exist_ok=True)
        (tacc_dir / "acceptance_report.json").write_text('{"status": "failed"}', encoding="utf-8")

        fb = self.agent.iteration_store.create_feedback(status="ready", items=[{"id": "FI-01"}])
        self.agent.iteration_store.save_draft({"change_id": "CR-active", "feedback_id": fb["feedback_id"], "status": "ready"})

        self.manager.rollback(self.pid, cp["checkpoint_id"])
        restored = self.manager.agent

        # 1) 旧草案标为 stale，活跃索引已清空，反馈记为 rolled_back
        self.assertIsNone(restored.iteration_store.active_feedback())
        self.assertEqual(restored.iteration_store.get_feedback(fb["feedback_id"])["status"], "rolled_back")
        self.assertEqual(restored.iteration_store.get_draft("CR-active")["status"], "stale")

        # 2) 回滚前证据已归档到 iteration-control/archived_evidence/
        archived_root = restored.iteration_store.root / "archived_evidence"
        manifests = list(archived_root.rglob("manifest.json"))
        self.assertTrue(manifests)
        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertTrue(manifest["evidence_available"])
        self.assertTrue(any(k.endswith("acceptance_report.json") for k in manifest["sha256"]))

        # 3) 回滚后再次生成交付单，delivery_seq 必须单调递增（DLV-0002），不覆盖 DLV-0001
        restored._create_delivery()
        self.assertEqual(restored.delivery["delivery_id"], "DLV-0002")
        self.assertTrue((restored.iteration_store.root / "deliveries" / "DLV-0001.json").is_file())
        self.assertTrue((restored.iteration_store.root / "deliveries" / "DLV-0002.json").is_file())

    def test_r25_transaction_crash_recovery_all_windows(self):
        """R25：覆盖 prepared(含已落盘快照窗口)、checkpoint_created、applying、applied、execution_started 恢复。"""
        self._finish_initial_delivery()
        store = self.agent.iteration_store

        # 1) prepared 窗口：快照已落盘带 txn_id，但事务尚未更新为 checkpoint_created
        txn_prep = store.create_transaction("idem-prep", "CR-prep")
        cp = self.agent._auto_checkpoint("pre_repair", name="窗口快照", txn_id=txn_prep["txn_id"])
        self.agent._recover_iterations()
        reloaded_prep = json.loads((store.root / "transactions" / f"{txn_prep['txn_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(reloaded_prep["status"], "aborted")
        self.assertEqual(reloaded_prep["pre_checkpoint_id"], cp["checkpoint_id"])

        # 2) checkpoint_created 窗口：未动工作区，恢复为 aborted
        txn_cp = store.create_transaction("idem-cp", "CR-cp")
        store.update_transaction(txn_cp["txn_id"], "checkpoint_created", pre_checkpoint_id=cp["checkpoint_id"])
        self.agent._recover_iterations()
        reloaded_cp = json.loads((store.root / "transactions" / f"{txn_cp['txn_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(reloaded_cp["status"], "aborted")

        # 3) applying 窗口：阻断自动调度并设置 _rollback_required
        txn_app = store.create_transaction("idem-app", "CR-app")
        store.update_transaction(txn_app["txn_id"], "checkpoint_created", pre_checkpoint_id=cp["checkpoint_id"])
        store.update_transaction(txn_app["txn_id"], "applying")
        self.agent._recover_iterations()
        self.assertEqual(self.agent._rollback_required, cp["checkpoint_id"])
        self.assertTrue(self.agent.global_paused)
        with self.assertRaises(RuntimeError):
            self.agent.resume_project()
        # 清理该事务以便测试后续窗口
        store.update_transaction(txn_app["txn_id"], "aborted", reason="cleaned")

        # 4) applied 窗口：重启置 global_paused=True，保留 _resume_txn，显式恢复推进到 execution_started
        self.agent.status = "running"
        txn_applied = store.create_transaction("idem-applied", "CR-applied", iteration_id=self.agent.iteration_id)
        store.update_transaction(txn_applied["txn_id"], "checkpoint_created", pre_checkpoint_id=cp["checkpoint_id"])
        store.update_transaction(txn_applied["txn_id"], "applying")
        store.update_transaction(txn_applied["txn_id"], "applied", iteration_id=self.agent.iteration_id)
        self.agent.global_paused = False
        self.agent._recover_iterations()
        self.assertIsNone(self.agent._rollback_required)
        self.assertTrue(self.agent.global_paused)
        self.assertEqual(self.agent._resume_txn["txn_id"], txn_applied["txn_id"])
        self.agent._resume_iteration()
        reloaded_started = json.loads((store.root / "transactions" / f"{txn_applied['txn_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(reloaded_started["status"], "execution_started")

        # 5) execution_started 窗口：已落盘但线程未启动即崩溃，重启后可恢复且不重复建快照
        self.agent.global_paused = False
        self.agent._recover_iterations()
        self.assertTrue(self.agent.global_paused)
        self.assertEqual(self.agent._resume_txn["status"], "execution_started")
        self.agent.resume_project()
        self.assertFalse(self.agent.global_paused)

    def test_r19_planning_feedback_marked_interrupted_on_restart(self):
        """R19：重启恢复时残留 planning 状态的反馈必须标为 interrupted。"""
        self._finish_initial_delivery()
        fb = self.agent.iteration_store.create_feedback(status="planning", items=[{"id": "FI-01"}])
        self.agent._recover_iterations()
        self.assertEqual(self.agent.iteration_store.get_feedback(fb["feedback_id"])["status"], "interrupted")

    def test_can_start_feedback_admission_matrix(self):
        """统一准入校验：仅允许 delivery_pending/draft、completed/confirmed、blocked/rejected 且无暂停/阻塞。"""
        # 未启动不允许
        self.assertFalse(self.agent.can_start_feedback())

        self._finish_initial_delivery()
        self.assertTrue(self.agent.can_start_feedback())

        # 暂停态不允许确认/发起
        self.agent.global_paused = True
        self.assertFalse(self.agent.can_start_feedback())
        self.agent.global_paused = False
        self.assertTrue(self.agent.can_start_feedback())

        # completed/confirmed 允许
        self.agent._decide_delivery("approve", "ok", "web")
        self.assertEqual(self.agent.status, "completed")
        self.assertTrue(self.agent.can_start_feedback())

        # 必须携带 X-IdeaFlow-Project / X-IdeaFlow-Epoch 请求头
        with self.assertRaises(ProjectConflict) as ctx:
            self.manager.require_project_context({})
        self.assertEqual(ctx.exception.code, "PROJECT_CONTEXT_CHANGED")
        good_headers = {
            "X-IdeaFlow-Project": self.pid,
            "X-IdeaFlow-Epoch": str(self.manager.active_epoch),
        }
        self.assertEqual(self.manager.require_project_context(good_headers)["active_project_id"], self.pid)


if __name__ == "__main__":
    unittest.main()
