"""规格流程编排测试：从案例到修订、人工问题与导出。"""

from __future__ import annotations

import json
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.audit import audit_hash
from ideaflow.confirm import confirm_spec
from ideaflow.contracts import ContractError
from ideaflow.snapshot import build as build_snapshot
from ideaflow.spec import load_spec, save_spec
from ideaflow.specflow import load_case, run


class RecordingAgent(MockAgent):
    """记录收到的阶段，用来验证规格流程是否真的走了讨论。"""

    def __init__(self) -> None:
        self.stages: list[str] = []

    def respond(self, stage, role, context):
        self.stages.append(stage)
        return super().respond(stage, role, context)

TIGHT = "campus-books-tight"


class RecordingAgent(MockAgent):
    def __init__(self) -> None:
        self.stages: list[str] = []

    def respond(self, stage, role, context):
        self.stages.append(stage)
        return super().respond(stage, role, context)


class DiscussionMappingTest(unittest.TestCase):
    def test_board_maps_to_snapshot_items(self) -> None:
        class Board:
            assumptions = [{"text": "学生愿意线下交易"}]
            open_questions = [{"text": "谁负责验收？", "blocking": True, "resolution": ""},
                              {"text": "已答问题", "blocking": False, "resolution": "已答"}]
            non_goals = [{"item": "在线支付", "reason": "资质不足"}]

            @staticmethod
            def unresolved_blocking():
                return [{"text": "范围不清", "consequence": "无法验收"}]

        snapshot = build_snapshot("做一个校园二手书小程序。", board=Board())
        texts = [item["text"] for item in snapshot.items]
        self.assertTrue(any(text.startswith("推断假设：") for text in texts))
        self.assertTrue(any(text.startswith("未解决阻断：") for text in texts))
        self.assertIn("谁负责验收？", texts)
        self.assertNotIn("已答问题", texts)
        self.assertTrue(any(text.startswith("不做 在线支付") for text in texts))
        blocking = [item for item in snapshot.items if item["text"].startswith("未解决阻断：")]
        self.assertEqual(blocking[0]["priority"], "must")


class SpecFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_human_confirmation_rebinds_review_to_exported_version(self) -> None:
        result = run("做一个书目查询工具", out_dir=self.root, discuss=True, confirm="测试确认人")
        path = result.out_dir
        draft = replace(load_spec(path), status="draft")
        save_spec(draft, path)

        result = confirm_spec(path, actor="human:web", reason="人工核对确认")
        spec = json.loads((path / "spec.json").read_text(encoding="utf-8"))
        ref = {"spec_id": spec["spec_id"], "version": spec["version"], "hash": spec["hash"]}
        self.assertEqual(result["version"], draft.version + 1)
        self.assertEqual(spec["status"], "confirmed")
        self.assertEqual(spec["review"]["status"], "approved")
        self.assertEqual(spec["review"]["spec_ref"], ref)
        audit = spec["review"]["audit"]
        self.assertEqual(audit["spec_ref"], ref)
        self.assertEqual(audit["hash"], audit_hash(audit))

    def test_discussion_stages_run_before_spec(self) -> None:
        agent = RecordingAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run(load_case("campus-books"), out_dir=folder,
                         agent=agent, discuss=True, confirm="测试确认人")
            for stage in ("clarify", "diverge", "baseline", "critique", "revise_draft", "verify_fix"):
                self.assertIn(stage, agent.stages)
            self.assertNotIn("synthesize", agent.stages)
            self.assertTrue((result.out_dir / "discussion").exists())
            self.assertTrue(list((result.out_dir / "discussion").glob("*/proposal.md")))
            baseline = json.loads((result.out_dir / "baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(baseline["status"], "published")
            self.assertTrue(baseline["gate"]["passed"])
            self.assertTrue(any(item["type"] == "requirement" and item.get("normal_flow")
                                and item.get("acceptance") for item in result.snapshot.items))

    def test_discussion_stage_list_matches_live_pipeline_substages(self) -> None:
        from ideaflow.specflow import DISCUSSION_STAGES
        self.assertEqual([key for key, _ in DISCUSSION_STAGES],
                         ["clarify", "diverge", "baseline", "critique", "respond", "gate"])
        labels = dict(DISCUSSION_STAGES)
        self.assertEqual(labels["baseline"], "需求初稿")
        self.assertEqual(labels["gate"], "门禁与发布")

    def test_discussion_is_off_by_default(self) -> None:
        agent = RecordingAgent()
        with tempfile.TemporaryDirectory() as folder:
            result = run(load_case("campus-books"), out_dir=folder, agent=agent, confirm="测试确认人")
            self.assertEqual(agent.stages, [])
            self.assertFalse((result.out_dir / "discussion").exists())
            self.assertFalse(any(item["source"]["section"] == "讨论补充"
                                 for item in result.snapshot.items))

    def test_tight_case_revises_then_escalates(self) -> None:
        result = run(load_case(TIGHT), out_dir=self.root, case_name=TIGHT, confirm="测试确认人")
        data = result.payload
        self.assertEqual(data["flow"], "spec")
        self.assertEqual(data["status"], "awaiting_human")
        self.assertEqual([row["spec_version"] for row in data["audits"]], [1, 2])
        self.assertEqual(len(data["revisions"]), 1)
        self.assertEqual(data["revisions"][0]["id"], "REV-001")
        self.assertEqual(data["revisions"][0]["recheck"]["resolved"], ["AUD-02"])
        self.assertRegex(data["question"]["id"], r"^HUMAN-Q-[0-9a-f]{12}$")
        self.assertIn("需人工决策", data["markdown"])
        self.assertIn(data["question"]["id"], data["markdown"])

    def test_artifacts_are_written(self) -> None:
        result = run(load_case(TIGHT), out_dir=self.root, case_name=TIGHT, confirm="测试确认人")
        for name in ("snapshot.v1.json", "race.json", "review.json",
                     "spec.v2.json", "spec.v2.md", "audit.v1.json", "audit.v2.json",
                     "revisions.json", "human_question.json", "manifest.json"):
            self.assertTrue((result.out_dir / name).exists(), name)
        manifest = json.loads((result.out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("human_question.json", manifest["files"])
        self.assertIn("spec.v2.md", manifest["files"])

    def test_payload_has_snapshot_drafts_and_tradeoffs(self) -> None:
        data = run(load_case(TIGHT), out_dir=self.root, case_name=TIGHT, confirm="测试确认人").payload
        self.assertEqual(data["snapshot"]["counts"],
                         {"requirement": 4, "constraint": 3, "open": 0})
        self.assertEqual(len(data["snapshot"]["items"]), 7)
        self.assertEqual([row["draft_id"] for row in data["drafts"]],
                         ["DRAFT-A", "DRAFT-B"])
        self.assertEqual(data["tradeoffs"]["counts"]["total"], 4)
        self.assertEqual(data["tradeoffs"]["headline"], "TRD-03")
        self.assertEqual(len(data["spec"]["modules"]), 4)

    def test_normal_case_escalates_without_revision(self) -> None:
        data = run(load_case("campus-books"), out_dir=self.root,
                   case_name="campus-books", confirm="测试确认人").payload
        self.assertEqual(len(data["audits"]), 1)
        self.assertEqual(data["revisions"], [])
        self.assertIsNotNone(data["question"])
        self.assertEqual(data["status"], "awaiting_human")

    def test_free_idea_can_pass_audit(self) -> None:
        data = run("做一个团队值班排班工具，支持换班和请假。",
                   out_dir=self.root, confirm="测试确认人").payload
        self.assertEqual(data["status"], "confirmed")
        self.assertIsNone(data["question"])
        self.assertTrue(data["audits"][0]["passed"])
        self.assertTrue(data["html"])

    def test_runs_get_unique_directories(self) -> None:
        first = run(load_case(TIGHT), out_dir=self.root, case_name=TIGHT, confirm="测试确认人")
        second = run(load_case(TIGHT), out_dir=self.root, case_name=TIGHT, confirm="测试确认人")
        self.assertNotEqual(first.run_id, second.run_id)

    def test_unknown_case_is_reported(self) -> None:
        with self.assertRaises(ContractError) as caught:
            load_case("not-exist")
        self.assertEqual(caught.exception.code, "CASE_NOT_FOUND")
        with self.assertRaises(ContractError) as caught:
            load_case("../secret")
        self.assertEqual(caught.exception.code, "INVALID_CASE")


if __name__ == "__main__":
    unittest.main()
