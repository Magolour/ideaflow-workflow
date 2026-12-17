"""通用规则与整合修订在讨论中闭合，人工只收到可回答的问题。"""
import tempfile
import unittest
from pathlib import Path

from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.gate_ledger import GateLedger
from ideaflow.human_gate import prepare_human_gate, validate_review
from ideaflow.pipeline import _pending_items
from ideaflow.triage import merge_duplicates


class DiscussionConvergenceTest(unittest.TestCase):
    def context(self, text):
        return {"items": [{"id": "Q-001", "text": text}],
                "evidence": {"IDEA": "做一个四则运算计算器"}, "final_gate": True}

    def decision(self):
        return {"id": "Q-001", "action": "converged", "category": "convention",
                "basis_ids": ["IDEA"], "resolution": "四则运算采用乘除先于加减的优先级。",
                "reason": "遵循通用数学惯例，避免用户把规则配置错。",
                "verification": "验证 2 + 3 * 4 的结果为 14。"}

    def test_convention_closes_with_auditable_decision_and_ledger(self):
        test = self

        class Agent:
            def respond(self, stage, role, context):
                test.assertEqual(stage, "human_review")
                return {"items": [test.decision()]}

        board = Blackboard("做一个四则运算计算器")
        question = board.add_question("四则运算的优先级应如何确定？", source="ba", blocking=True)
        with tempfile.TemporaryDirectory() as tmp:
            ledger = GateLedger.load(Path(tmp) / "gate.json")
            prepare_human_gate(board, Agent(), EventLog(), ledger=ledger)
            self.assertTrue(ledger.is_covered(question["id"]))
            self.assertFalse(ledger.failures())
            self.assertFalse(_pending_items(board, {}))
            self.assertEqual(question["resolution"], self.decision()["resolution"])
            self.assertIn("验证", board.decisions[-1]["reason"])
            self.assertNotEqual(board.decisions[-1]["decider"], "human")

    def test_convergence_requires_reason_verification_and_real_evidence(self):
        context = self.context("四则运算的优先级应如何确定？")
        for patch in ({"reason": ""}, {"verification": ""}, {"basis_ids": ["missing"]},
                      {"resolution": "待确认"}):
            with self.subTest(patch=patch), self.assertRaises(ContractError):
                validate_review({"items": [{**self.decision(), **patch}]}, context)

    def test_convention_cannot_fill_user_facts_or_reverse_constraints(self):
        with self.assertRaises(ContractError):
            validate_review({"items": [self.decision()]}, self.context("验收负责人是谁？"))
        context = self.context("首版四则运算是否支持括号？")
        context["evidence"]["C-0"] = "首版四则运算不支持括号"
        with self.assertRaises(ContractError):
            validate_review({"items": [{**self.decision(), "resolution": "首版四则运算支持括号"}]}, context)

    def test_integrity_repair_preserves_claim_in_decision(self):
        board = Blackboard("做一个计算器")
        board.claims = [{"id": "CLM-001", "text": "输入必须完整解析，拒绝非法尾随内容。"}]
        issue = {"id": "OBJ-001", "text": "整合复核发现主张被omitted：采纳清单未列出此条",
                 "integrity_claim": "CLM-001", "target": "CLM-001", "status": "open", "severity": "blocking"}
        board.objections.append(issue)

        class Agent:
            def respond(self, stage, role, context):
                return {"items": [{"id": "OBJ-001", "action": "converged", "category": "integrity",
                                   "resolution": "输入必须完整解析，拒绝非法尾随内容。",
                                   "reason": "补入已讨论的安全要求。", "basis_ids": ["CLM-001"],
                                   "verification": "验证 2 + 3 xyz 被拒绝。"}]}

        prepare_human_gate(board, Agent(), EventLog())
        self.assertEqual(issue["status"], "resolved")
        self.assertEqual(board.decisions[-1]["based_on"], ["CLM-001"])
        self.assertFalse(_pending_items(board, {}))

    def test_internal_review_cannot_be_delegated_or_leak_in_options(self):
        for original, text, options in (
            ("整合复核发现主张被omitted：采纳清单未列出此条", "是否采纳此条？", []),
            ("需要用户选择什么？", "请选择显示方式？", ["采纳清单未列出此条", "显示结果"]),
        ):
            context = self.context(original)
            with self.subTest(original=original), self.assertRaises(ContractError):
                validate_review({"items": [{"id": "Q-001", "action": "human",
                                           "questions": [{"text": text, "options": options}]}]}, context)

    def test_same_question_with_different_options_is_asked_once(self):
        board = Blackboard("做一个计算器")
        first = board.add_question("结果要保留末尾零吗？", source="ba", blocking=True)
        # 模拟两个父项分别拆出同一道题，但使用不同的选项措辞。
        second = dict(first, id="Q-002", parent_id="OBJ-002", options=[{"key": "A", "text": "保留"}])
        first.update(parent_id="OBJ-001", options=[{"key": "A", "text": "保留原格式"}])
        board.open_questions.append(second)
        merge_duplicates(board)
        self.assertEqual(second["duplicate_of"], first["id"])


if __name__ == "__main__":
    unittest.main()
