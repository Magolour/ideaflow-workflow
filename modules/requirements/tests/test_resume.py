"""最终门检查点恢复：只重跑分诊/人工门/收敛，不重跑讨论。"""

import tempfile
import unittest
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.pipeline import save_checkpoint
from ideaflow.resume import resume_final_gate


class ResolveAgent(MockAgent):
    def respond(self, stage, role, context):
        if stage == "human_review":
            return {"items": [{"id": row["id"], "action": "resolved",
                               "resolution": "只做命令行计算器",
                               "basis_ids": ["IDEA"]} for row in context["items"]]}
        return super().respond(stage, role, context)


class DiscussAgent(MockAgent):
    def respond(self, stage, role, context):
        if stage == "human_review":
            return {"items": [{"id": row["id"], "action": "discuss"}
                              for row in context["items"]]}
        return super().respond(stage, role, context)


class ResumeTest(unittest.TestCase):
    def make_checkpoint(self, agent_name="MockAgent"):
        self._tmp = tempfile.TemporaryDirectory()
        target = Path(self._tmp.name) / "run-1"
        target.mkdir()
        board = Blackboard("只做命令行计算器", [])
        board.stage = "guard"
        board.round = 2
        board.narrative = {key: "测试" for key in
                           ("background", "users", "value", "tech", "ops", "metrics")}
        board.add_question("是否只做命令行计算器？", source="review", blocking=True)
        events = EventLog()
        events.stage = "guard"
        path = save_checkpoint(
            target, board, events, idea="只做命令行计算器", constraints=[],
            answers={}, options=[], max_rounds=2, threshold=0.0,
            created_at="2026-12-09T10:00:00+08:00", agent_name=agent_name,
            warnings=[])
        return target, path

    def tearDown(self):
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_resume_final_gate_writes_result_without_rerunning_discussion(self):
        target, checkpoint = self.make_checkpoint()
        result = resume_final_gate(checkpoint, agent=ResolveAgent())
        self.assertTrue((target / "run.json").is_file())
        self.assertTrue((target / "proposal.md").is_file())
        self.assertEqual("consensus", result.report["consensus"]["state"])

    def test_resume_keeps_technical_error_when_repair_still_fails(self):
        class BrokenReview(MockAgent):
            def respond(self, stage, role, context):
                if stage == "human_review":
                    return {"items": [{"id": row["id"], "action": "resolved",
                                       "resolution": "只做命令行计算器",
                                       "basis_ids": ["FAKE"]}
                                      for row in context["items"]]}
                return super().respond(stage, role, context)

        target, checkpoint = self.make_checkpoint()
        with self.assertRaises(ContractError) as failure:
            resume_final_gate(checkpoint, agent=BrokenReview())
        self.assertEqual("TECHNICAL_ERROR", failure.exception.code)
        self.assertTrue((target / "checkpoint.json").is_file())
        self.assertFalse((target / "run.json").exists())

    def test_resume_turns_undecided_question_into_human_blocker_not_technical_error(self):
        target, checkpoint = self.make_checkpoint()
        result = resume_final_gate(checkpoint, agent=DiscussAgent())
        self.assertTrue((target / "run.json").is_file())
        self.assertEqual("no_consensus", result.report["consensus"]["state"])
        self.assertTrue(result.report["counts"]["blocking"]
                        or result.report["termination"]["reason"] == "human_decision")


if __name__ == "__main__":
    unittest.main()
