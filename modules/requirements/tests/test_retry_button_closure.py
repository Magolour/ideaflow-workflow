"""按钮重试闭环：复用确认快照/PRD、定向修复失败组、当前错误优先与日志去重。"""

from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.call_ledger import dedupe_call_log, unique_call_count
from ideaflow.drafts import Draft, design_contract_problems, run_groups
from ideaflow.race import GroupState, Race, load_race, retry_failed, save_race
from ideaflow.reviews import review_all
from ideaflow.server import Job, JobStore
from ideaflow.snapshot import build, save
from ideaflow.specflow import (classify_stop, confirm_snapshot,
                               _merge_ai_calls, run as run_spec)
from ideaflow.storage import read_json, write_json
from tests.test_closed_loop_baseline import baseline, requirement


class RetryButtonClosureTest(unittest.TestCase):
    def test_retry_preserves_confirmed_snapshot_signed_prd_and_completed_draft(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            result = run_spec(
                "做一个加法计算器", out_dir=base, discuss=True,
                agent=MockAgent(), confirm="测试")
            root = result.out_dir
            snapshot_version = result.snapshot.version
            confirm_snapshot(root, actor="测试", reason="初始确认",
                             version=snapshot_version,
                             hash_value=result.snapshot.hash)
            snapshot_before = (root / "snapshot.json").read_bytes()
            prd_path = root / f"prd.v{snapshot_version}.md"
            prd_before = prd_path.read_bytes()
            draft_a_before = (root / "drafts" / "DRAFT-A.json").read_bytes()
            draft_b = read_json(root / "drafts" / "DRAFT-B.json")
            (root / "drafts" / "DRAFT-B.json").unlink()

            race_doc = read_json(root / "race.json")
            race_doc["groups"]["B"].update({
                "state": "failed", "attempts": 1, "draft_hash": None,
                "error": {
                    "code": "DRAFT_DESIGN_INCOMPLETE",
                    "message": "旧设计仍有依赖环",
                    "path": "design",
                    "detail": {
                        "stage": "design_pending",
                        "draft_id": "DRAFT-B",
                        "design_repair_tasks": [{
                            "type": "MODULE_DEPENDENCY_INVALID",
                            "issue": "旧依赖环",
                        }],
                        "preserved": {"draft": draft_b},
                        "recoverable": True,
                    },
                },
            })
            write_json(root / "race.json", race_doc)
            write_json(root / "flow.json", {
                "run_id": root.name, "flow": "spec", "status": "error",
                "stop_reason": "design_pending", "stop_status": "design_pending",
                "failure_class": "design_pending", "failed_stage": "draft",
                "error": {"code": "GROUP_FAILED", "message": "旧草案失败"},
                "next_action": "按 design_repair_tasks 定向补齐设计",
                "design_repair_tasks": [{"issue": "旧依赖环"}],
            })

            store = JobStore(base)
            checkpoint = max((root / "discussion").glob("*/checkpoint.json"))
            job = store.create(
                idea="做一个加法计算器", constraints=[], answers={},
                max_rounds=2, threshold=0.7, flow="spec", confirmed_by=None,
                live=False, backend="api", require_snapshot_confirmation=True,
                run_dir=root, checkpoint=checkpoint, resume_artifacts=True)
            job.state = "error"
            job.finished_at = time.time()
            job.error = {"code": "GROUP_FAILED", "message": "旧草案失败"}
            store.retry(job)
            deadline = time.time() + 15
            while time.time() < deadline and job.state in {"queued", "running"}:
                time.sleep(0.03)

            self.assertEqual(job.state, "done", job.error)
            self.assertIsNone(job.error)
            self.assertEqual((root / "snapshot.json").read_bytes(), snapshot_before)
            self.assertEqual(prd_path.read_bytes(), prd_before)
            self.assertEqual((root / "drafts" / "DRAFT-A.json").read_bytes(),
                             draft_a_before)
            self.assertTrue((root / "drafts" / "DRAFT-B.json").is_file())
            self.assertEqual(load_race(root).failed_groups, [])
            self.assertNotEqual((read_json(root / "flow.json") or {}).get("error", {}).get("code"),
                                "STALE_PRD")

    def test_retry_failed_group_repairs_cycle_and_preserves_group_a(self):
        b = baseline(requirements=[
            requirement("R-01", name="录入", text="录入数据",
                        acceptance=["输入：保存 → 预期：显示已保存"]),
            requirement("R-02", name="查询", text="查询数据",
                        acceptance=["输入：查询 → 预期：显示结果"]),
        ])
        b.publish()
        snapshot = b.to_snapshot("测试").confirm("测试负责人")
        drafts = run_groups(snapshot)
        good_design = copy.deepcopy(drafts["B"].design)
        cyclic = copy.deepcopy(good_design)
        cyclic["modules"][0].setdefault("depends_on", []).append(
            cyclic["modules"][1]["module_key"])
        cyclic["modules"][1].setdefault("depends_on", []).append(
            cyclic["modules"][0]["module_key"])
        bad_draft = copy.deepcopy(drafts["B"])
        bad_draft.design = cyclic
        issues = design_contract_problems(bad_draft, snapshot)
        self.assertIn("MODULE_DEPENDENCY_INVALID", {row["type"] for row in issues})

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            save(snapshot, root)
            race = Race(
                snapshot.snapshot_id, snapshot.version, snapshot.hash,
                {
                    "A": GroupState(group="A", state="done", attempts=1,
                                    draft_hash=drafts["A"].hash),
                    "B": GroupState(
                        group="B", state="failed", attempts=1,
                        error={"code": "DRAFT_DESIGN_INCOMPLETE",
                               "message": "旧设计有依赖环", "path": "design",
                               "detail": {
                                   "stage": "design_pending",
                                   "draft_id": "DRAFT-B",
                                   "design_repair_tasks": issues,
                                   "preserved": {
                                       "decisions": bad_draft.decisions,
                                       "claims": bad_draft.claims,
                                       "packages": bad_draft.packages,
                                       "estimate": bad_draft.estimate,
                                       "design": bad_draft.design,
                                   },
                                   "recoverable": True,
                               }}),
                },
                features_fingerprint="", protocol_version="engineering-v1")
            race.drafts["A"] = drafts["A"]
            save_race(race, root)
            a_before = (root / "drafts" / "DRAFT-A.json").read_bytes()

            class RepairAgent:
                name = "cycle-repair"

                def __init__(self):
                    self.contexts = []

                def respond(self, stage, role, context):
                    self.contexts.append(copy.deepcopy(context))
                    if stage != "draft" or context.get("draft_task") != "design_repair":
                        raise AssertionError((stage, context.get("draft_task")))
                    return {"design": good_design}

            agent = RepairAgent()
            after = retry_failed(root, max_attempts=1, agent=agent)
            self.assertEqual(after.failed_groups, [])
            self.assertEqual(after.groups["A"].draft_hash, drafts["A"].hash)
            self.assertEqual(after.groups["A"].attempts, 1)
            self.assertEqual(after.drafts["B"].decisions, bad_draft.decisions)
            self.assertEqual((root / "drafts" / "DRAFT-A.json").read_bytes(), a_before)
            self.assertEqual(len(agent.contexts), 1)
            repair = agent.contexts[0]["design_repair"]
            task = next(row for row in repair["tasks"]
                        if row.get("type") == "MODULE_DEPENDENCY_INVALID")
            self.assertIn("拆分", task.get("fix_hint", ""))
            self.assertIn("回调注入", task.get("fix_hint", ""))
            self.assertTrue(task.get("cycle_edges"))
            self.assertEqual(task.get("allowed_resolutions"), [
                "split_data_layer_and_http_dispatch",
                "explicit_callback_injection_contract",
            ])
            self.assertTrue(review_all(snapshot, after.drafts)["verdict"]["eligible"])

    def test_current_stale_prd_error_wins_and_old_flow_becomes_history(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            write_json(root / "flow.json", {
                "run_id": root.name, "flow": "spec", "status": "error",
                "stop_reason": "design_pending", "stop_status": "design_pending",
                "failure_class": "design_pending", "failed_stage": "draft",
                "error": {"code": "GROUP_FAILED", "message": "B 组依赖环"},
                "next_action": "按 design_repair_tasks 补接口、依赖",
                "design_repair_tasks": [{"issue": "旧依赖环"}],
            })
            job = Job(id="job", idea="测试", constraints=[], answers={},
                      max_rounds=2, threshold=0.7, flow="spec", backend="mock")
            job.run_dir = root
            details = JobStore._failure_details(
                job, "STALE_PRD", "该版本已签核，不能覆盖旧版 PRD", None)

        self.assertEqual(classify_stop("STALE_PRD")["failure_class"], "source_invalid")
        self.assertEqual(details["failure_class"], "source_invalid")
        self.assertEqual(details["stop_status"], "source_invalid")
        self.assertEqual(details["stop_reason"], "source_invalid")
        self.assertEqual(details["design_repair_tasks"], [])
        self.assertIn("PRD", details["next_action"])
        self.assertNotIn("design_repair_tasks", details["current_action"])
        self.assertNotIn("补接口", details["current_action"])
        self.assertEqual(details["previous_failure"]["stop_status"], "design_pending")
        self.assertTrue(details["previous_failure"]["design_repair_tasks"])

    def test_merge_call_log_is_idempotent_and_counts_unique_calls(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "discussion"
            source.mkdir()
            rows = [
                {"call_id": "c1", "attempt": 0, "stage": "clarify"},
                {"call_id": "c2", "attempt": 0, "stage": "baseline"},
            ]
            (source / "ai_calls.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            destination = root / "ai_calls.jsonl"
            _merge_ai_calls(source, destination)
            _merge_ai_calls(source, destination)
            self.assertEqual(unique_call_count(destination), 2)
            self.assertEqual(destination.read_text(encoding="utf-8").count("\n"), 2)
            with destination.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(rows[0]) + "\n")
            self.assertEqual(dedupe_call_log(destination), 2)
            self.assertEqual(unique_call_count(destination), 2)


if __name__ == "__main__":
    unittest.main()
