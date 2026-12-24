"""功能清单来源协议、定向修复与 features 阶段恢复的生产入口回归。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ideaflow.agents import MockAgent
from ideaflow.contracts import ContractError
from ideaflow.features import (
    FEATURES_STATE_FILENAME,
    MAX_FEATURE_SOURCE_REPAIRS,
    build_context,
    feature_reference_prompt,
    normalize_features,
    read_features_state,
    synthesize,
)
from ideaflow.spec import _feature_refs
from ideaflow.specflow import run as run_spec
from tests.test_closed_loop_baseline import baseline, requirement


def _published_snapshot_with_bdec():
    b = baseline(
        idea="教务成绩与绩点管理",
        requirements=[
            requirement("R-01", name="成绩录入", text="教师录入百分制成绩"),
            requirement("R-02", name="绩点展示", text="学生查看绩点与已修学分"),
        ],
        reviews=False,
    )
    b.decisions = [
        {"id": "BDEC-001", "scope": "绩点制度", "choice": "绩点按五分制计算",
         "reason": "讨论决定", "policy": "default", "decision_key": "",
         "requirement_id": "R-02", "issue_id": ""},
        {"id": "BDEC-002", "scope": "界面标签", "choice": "使用中文标签",
         "reason": "没有明确需求映射的辅助决定", "policy": "default",
         "decision_key": "", "requirement_id": "", "issue_id": ""},
    ]
    b.decision_table = {"gpa": "五分制"}
    b.version = 1
    b.status = "published"
    b.published_by = "agent_consensus"
    b.published_at = "2026-12-23T10:00:00+08:00"
    b.add_reviews_for_all(round_no=1)
    snapshot = b.to_snapshot("教务成绩与绩点管理").confirm("测试负责人")
    board = SimpleNamespace(
        claims=[{"id": "CLM-001", "text": "绩点按五分制显示", "role": "ba",
                 "requirement_ids": ["R-02"]}],
        options=[],
        baseline=b.to_json(),
        objections=[],
        open_questions=[],
    )
    return snapshot, board


class FeatureReferenceProtocolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot, cls.board = _published_snapshot_with_bdec()
        cls.context = build_context("教务成绩与绩点管理", cls.snapshot, cls.board)

    def test_catalog_marks_types_and_allowed_fields(self):
        catalog = {row["id"]: row for row in self.context["reference_catalog"]}
        self.assertEqual(catalog["R-02"]["type"], "requirement")
        self.assertEqual(catalog["R-02"]["allowed_fields"], ["requirement_refs"])
        self.assertEqual(catalog["BDEC-001"]["type"], "behavior_decision")
        self.assertEqual(catalog["BDEC-001"]["allowed_fields"], ["evidence_refs"])
        self.assertEqual(catalog["BDEC-002"]["allowed_fields"], ["evidence_refs"])
        self.assertEqual(catalog["CLM-001"]["allowed_fields"], ["evidence_refs"])
        prompt = feature_reference_prompt(self.context)
        for text in ("R-01", "R-02", "BDEC-001", "BDEC-002", "CLM-001",
                     "requirement_refs", "evidence_refs", "类型"):
            self.assertIn(text, prompt)

    def test_synthesize_accepts_requirement_basis_and_bdec_evidence(self):
        seen = {}

        class Agent:
            name = "test"

            def respond(self, stage, role, context):
                seen.update(context)
                return {"features": [{
                    "name": "绩点查看", "description": "学生查看五分制绩点",
                    "requirement_refs": ["R-02"],
                    "evidence_refs": ["BDEC-001", "CLM-001"],
                    "inferred": False, "priority": "high",
                    "module_key": "grade", "module_name": "成绩模块",
                }]}

        with tempfile.TemporaryDirectory() as folder:
            payload = synthesize("教务成绩与绩点管理", self.snapshot, self.board,
                                 Agent(), folder)
            feature = payload["features"][0]
            self.assertEqual(feature["requirement_refs"], ["R-02"])
            self.assertEqual(feature["source_refs"], ["R-02"])
            self.assertEqual(feature["evidence_refs"], ["BDEC-001", "CLM-001"])
            self.assertIn("reference_catalog", seen)
            state = read_features_state(folder)
            self.assertEqual(state["status"], "validated")
            self.assertEqual(state["source"]["snapshot_hash"], self.snapshot.hash)
            self.assertEqual(state["source"]["baseline_hash"], self.board.baseline["hash"])
            self.assertTrue((Path(folder) / "features.json").is_file())

    def test_bdec_type_error_reports_inapplicable_and_repairs_only_sources(self):
        calls = []
        bad = {"features": [
            {"name": "绩点查看", "description": "学生查看五分制绩点",
             "requirement_refs": ["R-02"], "evidence_refs": ["BDEC-001"],
             "inferred": False, "priority": "high",
             "module_key": "grade", "module_name": "成绩模块"},
            {"name": "成绩录入", "description": "教师录入成绩",
             "requirement_refs": ["BDEC-001"], "inferred": False, "priority": "high",
             "module_key": "grade", "module_name": "成绩模块"},
        ]}
        repaired = {"features": [
            bad["features"][0],
            {"name": "成绩录入", "description": "教师录入成绩",
             "requirement_refs": ["R-01"], "evidence_refs": ["BDEC-001"],
             "source_refs": ["R-01"], "inferred": False, "priority": "high",
             "module_key": "grade", "module_name": "成绩模块"},
        ]}

        class Agent:
            name = "repair"

            def respond(self, stage, role, context):
                calls.append(context)
                return bad if len(calls) == 1 else repaired

        with tempfile.TemporaryDirectory() as folder:
            payload = synthesize("教务成绩与绩点管理", self.snapshot, self.board,
                                 Agent(), folder)
            self.assertEqual(len(calls), 2)
            repair = calls[1]["features_repair"]
            self.assertEqual(repair["error"]["code"], "FEATURE_REF_TYPE")
            self.assertIn("引用类型不适用", repair["error"]["message"])
            self.assertNotIn("来源不存在", repair["error"]["message"])
            self.assertEqual([row["id"] for row in repair["legal_requirement_catalog"]],
                             ["R-01", "R-02"])
            self.assertEqual(repair["previous_output"], bad)
            self.assertEqual([row["name"] for row in payload["features"]],
                             ["绩点查看", "成绩录入"])
            self.assertEqual([row["description"] for row in payload["features"]],
                             ["学生查看五分制绩点", "教师录入成绩"])
            self.assertEqual([row["module_key"] for row in payload["features"]],
                             ["grade", "grade"])
            self.assertEqual(payload["features"][1]["requirement_refs"], ["R-01"])
            self.assertEqual(payload["features"][1]["evidence_refs"], ["BDEC-001"])
            state = read_features_state(folder)
            self.assertEqual(state["status"], "validated")
            self.assertEqual(state["initial_raw_output"], bad)
            self.assertEqual(len(state["repair_attempts"]), 1)

    def test_nonexistent_ref_fails_without_auto_guessing_or_deleting(self):
        calls = []

        class Agent:
            name = "bad"

            def respond(self, stage, role, context):
                calls.append(context)
                return {"features": [{
                    "name": "成绩录入", "description": "教师录入成绩",
                    "requirement_refs": ["R-99"], "evidence_refs": ["BDEC-001"],
                    "inferred": False, "priority": "high",
                }]}

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                synthesize("教务成绩与绩点管理", self.snapshot, self.board, Agent(), folder)
            self.assertEqual(caught.exception.code, "FEATURE_REFS")
            self.assertIn("来源不存在：R-99", caught.exception.message)
            self.assertEqual(len(calls), MAX_FEATURE_SOURCE_REPAIRS + 1)
            state = read_features_state(folder)
            self.assertEqual(state["status"], "failed")
            self.assertEqual(state["error"]["code"], "FEATURE_REFS")
            self.assertIsNotNone(state["initial_raw_output"])
            self.assertFalse((Path(folder) / "features.json").exists())

    def test_unmapped_decision_is_evidence_and_requirement_is_required(self):
        calls = []
        bad = {"features": [{
            "name": "绩点查看", "description": "学生查看五分制绩点",
            "requirement_refs": [], "evidence_refs": ["BDEC-002", "CLM-001"],
            "inferred": False, "priority": "high",
            "module_key": "grade", "module_name": "成绩模块",
        }]}
        repaired = {"features": [{
            "name": "绩点查看", "description": "学生查看五分制绩点",
            "requirement_refs": ["R-02"], "evidence_refs": ["BDEC-002", "CLM-001"],
            "inferred": False, "priority": "high",
            "module_key": "grade", "module_name": "成绩模块",
        }]}

        class Agent:
            name = "repair"

            def respond(self, stage, role, context):
                calls.append(context)
                return bad if len(calls) == 1 else repaired

        with tempfile.TemporaryDirectory() as folder:
            payload = synthesize("教务成绩与绩点管理", self.snapshot, self.board,
                                 Agent(), folder)
            feature = payload["features"][0]
            self.assertEqual(feature["requirement_refs"], ["R-02"])
            self.assertEqual(feature["evidence_refs"], ["BDEC-002", "CLM-001"])
            self.assertIn("FEATURE_REQUIREMENT_MISSING",
                          calls[1]["features_repair"]["error"]["code"])
            self.assertEqual(_feature_refs(feature, self.snapshot, {}), ["R-02"])
            bdec_only = {**feature, "requirement_refs": ["BDEC-002"],
                         "source_refs": ["BDEC-002"]}
            self.assertEqual(_feature_refs(bdec_only, self.snapshot, {}), [])

    def test_repair_cannot_change_name_description_or_modules(self):
        bad = {"features": [{
            "name": "绩点查看", "description": "学生查看五分制绩点",
            "requirement_refs": ["BDEC-001"], "inferred": False, "priority": "high",
            "module_key": "grade", "module_name": "成绩模块",
        }]}
        rewritten = {"features": [{
            "name": "绩点查看", "description": "被改写的描述",
            "requirement_refs": ["R-02"], "evidence_refs": ["BDEC-001"],
            "inferred": False, "priority": "high",
            "module_key": "grade", "module_name": "成绩模块",
        }]}

        class Agent:
            name = "rewrite"

            def __init__(self):
                self.calls = 0

            def respond(self, stage, role, context):
                self.calls += 1
                return bad if self.calls == 1 else rewritten

        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                synthesize("教务成绩与绩点管理", self.snapshot, self.board, Agent(), folder)
            self.assertEqual(caught.exception.code, "FEATURE_REPAIR_STRUCTURE")

    def test_legacy_context_still_validates_old_source_refs(self):
        legacy_context = {
            "snapshot": {"items": [{"id": "R-01", "type": "requirement", "text": "成绩录入"}]},
            "claims": [{"id": "CLM-001", "text": "主张"}],
            "options": [],
        }
        data = {"features": [{
            "name": "成绩录入", "description": "教师录入成绩",
            "source_refs": ["R-01"], "inferred": False, "priority": "high",
        }]}
        result = normalize_features(data, legacy_context)
        self.assertEqual(result["features"][0]["source_refs"], ["R-01"])


CASE = "做一个校园二手书交易小程序"


class FeaturesRecoveryTest(unittest.TestCase):
    class BrokenFeaturesAgent(MockAgent):
        name = "broken-features"

        def respond(self, stage, role, context):
            if stage == "features":
                return {"features": [{
                    "name": "教材发布", "description": "发布二手教材",
                    "requirement_refs": ["BDEC-001"], "evidence_refs": ["CLM-001"],
                    "inferred": True, "priority": "high",
                }]}
            return super().respond(stage, role, context)

    class RecordingAgent(MockAgent):
        name = "recorder"

        def __init__(self):
            self.stages = []

        def respond(self, stage, role, context):
            self.stages.append(stage)
            if stage == "features":
                requirements = [
                    row["id"] for row in context.get("snapshot", {}).get("items", [])
                    if row.get("type") == "requirement"
                ]
                return {"features": [{
                    "name": "教材发布", "description": "发布二手教材",
                    "requirement_refs": [requirements[0]],
                    "evidence_refs": ["CLM-001"],
                    "inferred": True, "priority": "high",
                }]}
            return super().respond(stage, role, context)

    def test_failure_state_saved_and_recovery_reuses_discussion_and_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ContractError) as caught:
                run_spec(CASE, out_dir=folder, discuss=True,
                         agent=self.BrokenFeaturesAgent(), confirm="测试确认人")
            self.assertIn(caught.exception.code,
                          {"FEATURE_REFS", "FEATURE_REF_TYPE",
                           "FEATURE_REPAIR_STRUCTURE"})
            run_dir = next(Path(folder).glob("*-spec-*"))
            state = read_features_state(run_dir)
            self.assertEqual(state["stage"], "features")
            self.assertEqual(state["status"], "failed")
            self.assertTrue(state["source"]["snapshot_id"])
            self.assertTrue(state["source"]["snapshot_hash"])
            self.assertIsNotNone(state["initial_raw_output"])
            self.assertTrue((run_dir / FEATURES_STATE_FILENAME).is_file())
            self.assertFalse((run_dir / "features.json").exists())
            snapshot_before = (run_dir / "snapshot.json").read_bytes()

            second = self.RecordingAgent()
            result = run_spec(CASE, out_dir=folder, discuss=True, agent=second,
                              target_dir=run_dir, cache_path=run_dir / "model_cache.json",
                              confirm="测试确认人")
            self.assertEqual(result.out_dir, run_dir)
            self.assertTrue((run_dir / "features.json").is_file())
            self.assertEqual((run_dir / "snapshot.json").read_bytes(), snapshot_before)
            self.assertIn("features", second.stages)
            for stage in ("clarify", "diverge", "baseline", "critique",
                          "revise_draft", "verify_fix"):
                self.assertNotIn(stage, second.stages)
            state = read_features_state(run_dir)
            self.assertEqual(state["status"], "validated")

    def test_missing_or_invalid_features_reprocesses_only_features_and_keeps_confirm_gate(self):
        idea = "做一个简单的网页版待办清单"
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            target = base / "run-features-recovery"
            with self.assertRaises(ContractError):
                run_spec(idea, out_dir=base, target_dir=target, discuss=True,
                         agent=self.BrokenFeaturesAgent(),
                         require_snapshot_confirmation=True)
            self.assertTrue((target / "snapshot.json").is_file())
            snapshot_doc = json.loads((target / "snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(snapshot_doc["status"], "draft")
            self.assertIsNone(snapshot_doc.get("confirmed_by"))
            self.assertFalse((target / "features.json").exists())
            state = read_features_state(target)
            self.assertEqual(state["status"], "failed")

            # 人为放入失效 features.json：恢复时不能直接读取它，也不能伪造快照确认。
            (target / "features.json").write_text(
                json.dumps({"features": [{"id": "F-01", "name": "坏"}]}, ensure_ascii=False),
                encoding="utf-8")
            second = self.RecordingAgent()
            pending = run_spec(idea, out_dir=base, target_dir=target, discuss=True,
                               agent=second, require_snapshot_confirmation=True)
            self.assertEqual(pending.payload.get("waiting_type"), "snapshot_confirmation")
            self.assertTrue(pending.payload.get("features"))
            snapshot_after = json.loads((target / "snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(snapshot_after["status"], "draft")
            self.assertIsNone(snapshot_after.get("confirmed_by"))
            self.assertEqual(snapshot_after["hash"], snapshot_doc["hash"])
            self.assertIn("features", second.stages)
            for stage in ("clarify", "diverge", "baseline", "critique"):
                self.assertNotIn(stage, second.stages)
            payload = json.loads((target / "features.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(payload["features"]), 1)
            self.assertTrue(all(row.get("requirement_refs") for row in payload["features"]))
            self.assertEqual(read_features_state(target)["status"], "validated")


class FeaturesJobRetryTest(unittest.TestCase):
    def test_failed_spec_job_retries_from_features_without_restarting_discussion(self):
        from ideaflow.server import JobStore

        with tempfile.TemporaryDirectory() as folder:
            store = JobStore(Path(folder))
            job = store.create(idea=CASE, constraints=[], answers={}, max_rounds=2,
                               threshold=0.7, flow="spec", confirmed_by="测试确认人",
                               live=True)
            broken = FeaturesRecoveryTest.BrokenFeaturesAgent()
            with patch.object(store, "_agent", return_value=broken):
                store._execute(job)
            self.assertEqual(job.state, "error")
            self.assertIsNotNone(job.run_dir)
            self.assertTrue(job.error.get("recoverable"), job.error)
            self.assertTrue(job.error.get("retry_allowed"), job.error)
            run_dir = job.run_dir
            snapshot_before = (run_dir / "snapshot.json").read_bytes()
            self.assertEqual(read_features_state(run_dir)["status"], "failed")

            second = FeaturesRecoveryTest.RecordingAgent()
            with patch.object(store, "_agent", return_value=second):
                store.retry(job)
                deadline = time.time() + 20
                while job.state == "running" and time.time() < deadline:
                    time.sleep(0.05)
            self.assertEqual(job.state, "done", job.error)
            self.assertEqual(job.run_dir, run_dir)
            self.assertTrue((run_dir / "features.json").is_file())
            self.assertEqual((run_dir / "snapshot.json").read_bytes(), snapshot_before)
            self.assertEqual(read_features_state(run_dir)["status"], "validated")
            self.assertIn("features", second.stages)
            for stage in ("clarify", "diverge", "baseline", "critique",
                          "revise_draft", "verify_fix"):
                self.assertNotIn(stage, second.stages)


if __name__ == "__main__":
    unittest.main()
