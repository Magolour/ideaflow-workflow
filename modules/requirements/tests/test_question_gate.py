"""跨输入人工问题出口：语义归并、可答性、内部处理与失败关闭。"""
import os
import tempfile
import unittest
from unittest.mock import patch
from copy import deepcopy
from pathlib import Path

from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.gate_ledger import GateLedger
from ideaflow.human_gate import apply_gate_answers
from ideaflow.pipeline import _pending_items, clarify_questions, run
from ideaflow.question_gate import audit_human_gate, reviewed_question


def approve(row, **changes):
    return {"id": row["id"], "action": "approve", "category": "user_fact", "text": row["text"],
            "options": [], "why_human": "这是项目方实际掌握的事实，讨论无法核实。",
            "impact": "用于确认此次交付的实际条件。", "answer_hint": "请填写你已知的实际情况。",
            "recommendation": "", "decision_key": {"subject": row["text"], "condition": "首版", "dimension": "项目事实"},
            **changes}


class AuditAgent:
    def __init__(self, handler):
        self.handler = handler
        self.contexts = []

    def respond(self, stage, role, context):
        assert stage == "question_audit"
        assert role.id == "ba"
        self.contexts.append(deepcopy(context))
        return self.handler(context)


class QuestionGateTest(unittest.TestCase):
    def board(self, *questions):
        board = Blackboard("构建一个业务工具")
        for text in questions:
            row = board.add_question(text, source="gate", blocking=True)
            row.update(human_ready=True, options=[])
        return board

    def audit(self, board, handler):
        agent = AuditAgent(handler)
        audit_human_gate(board, agent, EventLog())
        return agent

    def test_semantic_identity_merges_paraphrases_across_domains(self):
        cases = [("谁负责验收交付成果？", "完成后由哪位同事确认通过？", "交付验收", "负责人"),
                 ("首版订单要保存多久？", "订单记录多长时间后归档？", "订单记录", "保存时长"),
                 ("课程预约首版面向谁？", "哪些人可以使用第一版选课预约？", "课程预约", "目标用户")]
        for left, right, subject, dimension in cases:
            with self.subTest(subject=subject):
                board = self.board(left, right)
                key = dict(subject=subject, condition="首版", dimension=dimension)
                self.audit(board, lambda context: {"items": [approve(row, decision_key=key) for row in context["items"]]})
                items = _pending_items(board, {}, reviewed=True)
                self.assertEqual(len(items), 1)
                self.assertEqual(board.open_questions[1]["duplicate_of"], items[0]["id"])
                apply_gate_answers(board, {items[0]["id"]: "项目负责人确认"})
                self.assertTrue(all(row.get("resolution") for row in board.open_questions))

    def test_semantic_dedup_has_global_context_across_batches(self):
        board = self.board(*(f"预约用途{chr(65 + i)}由谁确认？" for i in range(14)))
        key = dict(subject="预约验收", condition="首版", dimension="负责人")
        agent = self.audit(board, lambda context: {"items": [approve(row, decision_key=key) for row in context["items"]]})
        self.assertGreaterEqual(len(agent.contexts), 2)
        self.assertTrue(all(len(context["all_questions"]) == 14 for context in agent.contexts))
        self.assertEqual(len(_pending_items(board, {}, reviewed=True)), 1)

    def test_previously_answered_paraphrase_reuses_answer(self):
        board = self.board("谁负责验收？", "由哪位同事确认交付完成？")
        board.resolve_question("Q-001", "由王经理验收", owner="human")
        self.audit(board, lambda context: {"items": [{"id": "Q-002", "action": "duplicate",
                   "target_id": "Q-001", "reason": "两道题都在确认交付验收负责人"}]})
        self.assertEqual(board.open_questions[1]["resolution"], "由王经理验收")
        self.assertEqual(_pending_items(board, {}, reviewed=True), [])

    def test_different_conditions_and_counts_cannot_be_merged(self):
        for left, right in (("预约成功时如何提醒？", "预约失败时如何提醒？"),
                            ("保存30天后如何处理？", "保存60天后如何处理？")):
            with self.subTest(left=left):
                board = self.board(left, right)
                self.audit(board, lambda context: {"items": [approve(context["items"][0])] + [
                    {"id": "Q-002", "action": "duplicate", "target_id": "Q-001", "reason": "两道题都涉及提醒或保存处理"}]})
                self.assertFalse(board.open_questions[1].get("duplicate_of"))
                self.assertEqual(board.open_questions[1]["triage"], "technical_error")

    def test_internal_convention_resolved_without_human(self):
        board = self.board("四则运算的同级运算应从哪边开始？")
        board.idea = "提供四则运算的计算器"
        self.audit(board, lambda context: {"items": [{"id": "Q-001", "action": "resolve", "decision": {
            "action": "converged", "category": "convention", "basis_ids": ["IDEA"],
            "resolution": "四则运算的同级运算从左向右求值。", "reason": "遵循通用数学规则。",
            "verification": "验证 8 / 4 / 2 的结果为 1。"}}]})
        self.assertEqual(_pending_items(board, {}, reviewed=True), [])
        self.assertIn("从左向右", board.open_questions[0]["resolution"])
        self.assertEqual(board.decisions[-1]["decider"], "system:discussion")

    def test_guidance_allows_user_facing_calculation_words(self):
        board = self.board("计算器是否支持像 1+2×3 这样的混合算式？")
        hint = "可以输入 1+2×3 这样的表达式，程序会按先乘除后加减的顺序计算并给出结果。"
        self.audit(board, lambda context: {"items": [approve(context["items"][0], answer_hint=hint)]})
        item, = _pending_items(board, {}, reviewed=True)
        self.assertEqual(item["answer_hint"], hint)

    def test_bad_approval_never_escapes_even_for_legacy_human_ready_cards(self):
        for changes in ({"why_human": ""}, {"impact": ""}, {"answer_hint": ""}, {"decision_key": {}},
                        {"text": "采用清单未列出此条？"}, {"text": "关于此项：若直接执行用户输入"},
                        {"text": "谁验收，预算是多少？"},
                        {"category": "business_tradeoff", "options": [], "recommendation": ""}):
            with self.subTest(changes=changes):
                board = self.board("首版交付由谁验收？")
                self.audit(board, lambda context: {"items": [approve(context["items"][0], **changes)]})
                self.assertFalse(reviewed_question(board.open_questions[0]))
                self.assertEqual(_pending_items(board, {}, reviewed=True), [])
                self.assertEqual(board.open_questions[0]["triage"], "technical_error")

    def test_business_choice_includes_help_and_discussion_recommendation(self):
        board = self.board("首版服务面向哪个地区？")
        self.audit(board, lambda context: {"items": [approve(context["items"][0], category="business_tradeoff",
            options=["仅本市，先满足本地需求", "全国，覆盖更多用户"], recommendation="建议先在本市验证服务流程。",
            why_human="服务覆盖地区取决于项目方的实际运营资源。", answer_hint="请选择首版实际能够服务的地区。")]} )
        item, = _pending_items(board, {}, reviewed=True)
        for key in ("why_human", "impact", "answer_hint", "recommendation"):
            self.assertTrue(item[key])
        self.assertEqual(len(item["options"]), 2)

    def test_tolerant_gate_defers_failed_items_instead_of_failing_run(self):
        board = self.board("由谁验收首版？")
        agent = AuditAgent(lambda context: {"items": []})
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger.load(Path(folder) / "gate.json")
            with patch.dict(os.environ, {"IDEAFLOW_GATE_TOLERANT": "1"}):
                audit_human_gate(board, agent, EventLog(), ledger=ledger)
            self.assertEqual(ledger.failures(), [])
            row = board.open_questions[0]
            self.assertEqual(row["triage"], "technical_deferred")
            self.assertFalse(row["blocking"])
            self.assertFalse(row.get("human_ready"))

    def test_failed_audit_is_bounded_and_recorded_in_ledger(self):
        board = self.board("由谁验收首版？")
        agent = AuditAgent(lambda context: {"items": []})
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger.load(Path(folder) / "gate.json")
            audit_human_gate(board, agent, EventLog(), ledger=ledger)
            self.assertEqual(len(agent.contexts), 3)
            self.assertTrue(ledger.failures())
            self.assertEqual(_pending_items(board, {}, reviewed=True), [])

    def test_invalid_batch_recovers_by_splitting_into_smaller_requests(self):
        board = self.board(*(f"项目{letter}的联络人是谁？" for letter in "ABCDEF"))

        def respond(context):
            if len(context["items"]) > 1:
                raise ContractError("LLM_BAD_OUTPUT", "JSON 被截断", "question_audit")
            return {"items": [approve(context["items"][0])]}

        agent = self.audit(board, respond)
        sizes = [len(context["items"]) for context in agent.contexts]
        self.assertEqual(sizes, [6, 3, 3, 1, 1, 1, 1, 1, 1])
        self.assertEqual(len(_pending_items(board, {}, reviewed=True)), 6)

    def test_parallel_batches_merge_to_earliest_question(self):
        from threading import Barrier

        board = self.board(*(f"预约用途{chr(65 + i)}由谁确认？" for i in range(12)))
        barrier = Barrier(2, timeout=3)
        key = dict(subject="预约验收", condition="首版", dimension="负责人")

        def respond(context):
            barrier.wait()
            return {"items": [approve(row, decision_key=key) for row in context["items"]]}

        audit_human_gate(board, AuditAgent(respond), EventLog(), workers=2)
        items = _pending_items(board, {}, reviewed=True)
        self.assertEqual([item["id"] for item in items], ["Q-001"])
        self.assertTrue(all(row.get("duplicate_of") == "Q-001" for row in board.open_questions[1:]))

    def test_resume_reuses_approved_cards_and_rechecks_changed_cards(self):
        board = self.board("仓库的联系人是谁？", "车间的负责人是谁？")
        agent = AuditAgent(lambda context: {"items": [approve(row) for row in context["items"]]})
        audit_human_gate(board, agent, EventLog())
        restored = Blackboard.from_snapshot(board.snapshot())
        restored.open_questions[1]["text"] = "门店的负责人是谁？"
        agent.contexts.clear()
        audit_human_gate(restored, agent, EventLog(), reuse_approved=True)
        self.assertEqual([[row["id"] for row in ctx["items"]] for ctx in agent.contexts], [["Q-002"]])
        self.assertEqual(len(_pending_items(restored, {}, reviewed=True)), 2)

    def test_content_change_invalidates_review(self):
        board = self.board("由谁验收首版？", "首版上线日期是哪天？")
        self.audit(board, lambda context: {"items": [approve(row) for row in context["items"]]})
        self.assertTrue(reviewed_question(board.open_questions[0]))
        board.open_questions[0]["text"] = "改用哪个数据库索引？"
        self.assertEqual([row["id"] for row in _pending_items(board, {}, reviewed=True)], ["Q-002"])

    def test_initial_bad_response_can_recover_at_final_gate_for_other_inputs(self):
        cases = [
            ("做一个设备预约系统", "设备预约由谁审批？"),
            ("做一个门店库存台账", "门店盘点由谁批准？"),
            ("做一个课程报名工具", "课程报名由谁确认？"),
        ]
        for idea, question in cases:
            with self.subTest(idea=idea), tempfile.TemporaryDirectory() as folder:
                class RecoveringAgent(MockAgent):
                    def respond(self, stage, role, context):
                        if stage == "clarify":
                            return {"role": role.id, "questions": [question]}
                        if stage == "question_audit" and not any(
                                identifier.startswith("CLM-") for identifier in context["discussion_evidence"]):
                            raise ContractError("LLM_BAD_OUTPUT", "首轮 JSON 损坏", stage)
                        return super().respond(stage, role, context)

                shown = []
                def answer(items):
                    shown.extend(item["text"] for item in items)
                    return {item["id"]: "由项目方指定的管理员负责" for item in items}
                result = run(idea, agent=RecoveringAgent(), out_dir=folder,
                             await_answers=True, answer_gate=answer)
                self.assertEqual(shown.count(question), 1)
                self.assertTrue(any(row.get("owner") == "human" and row.get("resolution")
                                    and row["text"] == question for row in result.board.open_questions))

    def test_optional_audit_failure_does_not_block_a_valid_business_question(self):
        board = self.board("采购订单由谁批准？", "一季度通常使用几次？")
        optional = board.open_questions[1]
        optional["blocking"] = False
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger.load(Path(folder) / "gate.json")
            agent = AuditAgent(lambda context: {"items": [approve(row) for row in context["items"]
                                                          if row["id"] != optional["id"]]})
            audit_human_gate(board, agent, EventLog(), ledger=ledger)
            self.assertEqual(optional["triage"], "technical_deferred")
            self.assertFalse(ledger.failures())
            self.assertEqual([row["id"] for row in _pending_items(board, {}, reviewed=True)], ["Q-001"])

    def test_internal_resolution_is_not_recorded_as_a_human_answer(self):
        from ideaflow.human_gate import _register_single_field, gate_cover_from_answers
        board = self.board("交付内容应如何解析？")
        row = board.open_questions[0]
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger.load(Path(folder) / "gate.json")
            _register_single_field(ledger, row)
            row.update(resolution="完整解析输入内容", owner="system:discussion")
            gate_cover_from_answers(board, ledger)
            field, = ledger.item(row["id"])["fields"]
            self.assertEqual(field["coverage"]["kind"], "discussion")
            self.assertEqual(ledger.request(row["id"])["actor"], "system:discussion")

    def test_clarify_and_run_do_not_publish_when_audit_fails(self):
        class BrokenAudit(MockAgent):
            def respond(self, stage, role, context):
                if stage == "question_audit":
                    return {"items": []}
                return super().respond(stage, role, context)

        with self.assertRaises(ContractError):
            clarify_questions("做一个预约工具", agent=BrokenAudit())
        with tempfile.TemporaryDirectory() as folder:
            published = []
            with self.assertRaises(ContractError):
                run("做一个预约工具", agent=BrokenAudit(), out_dir=folder, await_answers=True,
                    answer_gate=lambda items: published.append(items) or {})
            self.assertFalse(published)


if __name__ == "__main__":
    unittest.main()
