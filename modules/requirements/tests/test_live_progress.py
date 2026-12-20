"""测试 Job.live_progress 在 pipeline.run / specflow.run 中的实时更新与 Job.view() 透出。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.contracts import ContractError
from ideaflow.pipeline import run as run_pipeline
from ideaflow.server import Job, JobStore
from ideaflow.specflow import run as run_specflow


class _FailingRoleAgent(MockAgent):
    """让指定角色在 diverge 阶段失败，验证 failed_roles 实时记录。"""

    def __init__(self, fail_role: str = "risk") -> None:
        super().__init__()
        self.fail_role = fail_role

    def respond(self, stage: str, role: Any, context: dict[str, Any]) -> dict[str, Any]:
        if stage == "diverge" and role.id == self.fail_role:
            raise ContractError("MOCK_FAIL", "模拟角色超时", role.id)
        return super().respond(stage, role, context)


class LiveProgressTests(unittest.TestCase):
    def test_running_spec_job_exposes_discussion_before_spec_artifacts_exist(self) -> None:
        baseline_started = threading.Event()
        release_baseline = threading.Event()

        class PausedBaselineAgent(MockAgent):
            def respond(self, stage, role, context):
                if stage == "baseline":
                    baseline_started.set()
                    if not release_baseline.wait(8):
                        raise AssertionError("live payload was not checked before the draft")
                return super().respond(stage, role, context)

        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job = store.create(idea="制作校园失物招领工作台", constraints=[], answers={},
                               max_rounds=1, threshold=0.7, flow="spec", live=True)
            with patch.object(store, "_agent", return_value=PausedBaselineAgent()):
                store.submit(job)
                try:
                    self.assertTrue(baseline_started.wait(8))
                    view = job.view(store=store)
                    self.assertEqual(view["state"], "running")
                    self.assertFalse((job.run_dir / "snapshot.json").exists())
                    live = view["live_result"]["discussion"]
                    self.assertGreater(live["feed_seq"], 0)
                    self.assertTrue(any(row["role"] == "ba" for row in live["claims"]))
                    self.assertTrue(any(row["action"] == "claims_written" for row in live["events"]))
                    live["claims"].clear()
                    self.assertTrue(job.view(store=store)["live_result"]["discussion"]["claims"])
                finally:
                    release_baseline.set()
                    job._worker.join(10)
            self.assertEqual(job.state, "done", job.error)
            self.assertIn("discussion", job.view(store=store)["result"])

    def test_pipeline_emits_substages_and_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job = store.create(
                idea="校园二手书交易小程序",
                constraints=["两周交付"],
                answers={},
                max_rounds=1,
                threshold=0.7,
                flow="proposal",
            )
            snapshots: list[dict[str, Any]] = []

            def on_event(ev: dict[str, Any]) -> None:
                job.apply_progress_event(ev, store)
                snapshots.append(job.view(include_result=False)["live_progress"])

            run_pipeline(
                job.idea,
                constraints=job.constraints,
                out_dir=Path(tmp),
                max_rounds=1,
                on_progress_event=on_event,
            )

            self.assertTrue(snapshots)
            final_lp = job.view(include_result=False)["live_progress"]
            self.assertEqual(final_lp["phase"], "discussion")
            for sub in ("clarify", "diverge", "critique", "respond"):
                self.assertIn(sub, final_lp["completed_substages"])
            self.assertEqual(final_lp["active_roles"], [])
            # 验证运行期间曾经出现过 diverge 阶段 active_roles 和 role_claims 递增
            diverge_active = [
                s for s in snapshots
                if s["substage"] == "diverge" and s["active_roles"]
            ]
            self.assertTrue(diverge_active)
            self.assertTrue(any("tech" in s["active_roles"] for s in diverge_active))
            self.assertGreater(final_lp["role_claims"].get("ba", 0), 0)
            self.assertGreater(final_lp["role_claims"].get("tech", 0), 0)
            # 验证 synthesizer 角色也曾被激活
            self.assertTrue(any("synthesizer" in s["active_roles"] for s in snapshots))

    def test_pipeline_records_failed_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job = store.create(
                idea="校园二手书交易小程序",
                constraints=[],
                answers={},
                max_rounds=1,
                threshold=0.7,
                flow="proposal",
            )
            failed_seen = False

            def on_event(ev: dict[str, Any]) -> None:
                nonlocal failed_seen
                job.apply_progress_event(ev, store)
                lp = job.view(include_result=False)["live_progress"]
                if lp["substage"] == "diverge" and "risk" in lp["failed_roles"]:
                    failed_seen = True

            run_pipeline(
                job.idea,
                out_dir=Path(tmp),
                agent=_FailingRoleAgent("risk"),
                max_rounds=1,
                on_progress_event=on_event,
            )
            self.assertTrue(failed_seen)

    def test_specflow_emits_spec_steps_and_job_view_exposes_live_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job = store.create(
                idea="做一个校园失物招领小程序，支持拍照发布、按校区筛选和认领通知",
                constraints=["两周交付"],
                answers={},
                max_rounds=1,
                threshold=0.7,
                flow="spec", confirmed_by="测试确认人",
            )
            seen_steps: list[str] = []

            def on_event(ev: dict[str, Any]) -> None:
                job.apply_progress_event(ev, store)
                lp = job.view(include_result=False)["live_progress"]
                step = lp["spec_step"]
                if step and (not seen_steps or seen_steps[-1] != step):
                    seen_steps.append(step)

            run_specflow(
                job.idea,
                job.constraints,
                out_dir=Path(tmp),
                discuss=True, confirm="测试确认人",
                discuss_rounds=1,
                on_progress_event=on_event,
            )

            view = job.view(include_result=False)
            self.assertIn("live_progress", view)
            lp = view["live_progress"]
            for step in ("discussion", "snapshot", "features", "drafts", "review", "spec", "audit", "done"):
                self.assertIn(step, lp["completed_spec_steps"])
                self.assertIn(step, seen_steps)
            self.assertEqual(lp["spec_step"], "done")
            # 确保返回的是拷贝，修改不影响 Job 内部状态
            lp["completed_spec_steps"].append("tampered")
            self.assertNotIn("tampered", job.view(include_result=False)["live_progress"]["completed_spec_steps"])

    def test_jobstore_execute_spec_populates_live_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job = store.create(
                idea="做一个实验室预约系统",
                constraints=[],
                answers={},
                max_rounds=1,
                threshold=0.7,
                flow="spec", confirmed_by="测试确认人",
                live=False,
            )
            store._execute(job)
            self.assertEqual(job.state, "done")
            view = job.view()
            self.assertIn("live_progress", view)
            self.assertEqual(view["live_progress"]["spec_step"], "done")
            self.assertIn("diverge", view["live_progress"]["completed_substages"])
            self.assertIn("audit", view["live_progress"]["completed_spec_steps"])


if __name__ == "__main__":
    unittest.main()
