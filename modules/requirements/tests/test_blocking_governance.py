"""Deterministic regressions for the final requirements gate."""
import unittest

from ideaflow.agents import LLMAgent, MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.human_gate import apply_gate_answers, prepare_human_gate, validate_review
from ideaflow.pipeline import _pending_items, require_resolved_blockers
from ideaflow.roles import role_card
from ideaflow.triage import triage_questions


class BlockingGovernanceTest(unittest.TestCase):
    def test_unclassified_blockers_do_not_become_human_questions(self):
        class Discuss(MockAgent):
            def respond(self, stage, role, context):
                return {"items": [{"id": row["id"], "action": "discuss"}
                                  for row in context["items"]]}

        board = Blackboard("归档工单", [])
        for text in ("工单导出采用什么格式？", "未授权请求应如何处理？",
                     "归档读取失败时怎样提示？"):
            board.add_question(text, source="review", blocking=True)
        prepare_human_gate(board, Discuss(), EventLog())
        self.assertEqual(_pending_items(board, {}), [])
        self.assertTrue(all(row.get("triage") == "technical_error"
                            for row in board.open_questions))
        with self.assertRaises(ContractError) as failure:
            require_resolved_blockers(board)
        self.assertEqual(failure.exception.code, "TECHNICAL_ERROR")

    def test_calculator_review_keeps_discussion_work_off_the_human_panel(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from ideaflow.gate_ledger import GateLedger
        from ideaflow.snapshot import build

        class Reviewer(MockAgent):
            name = "cli"

            def respond(self, stage, role, context):
                replies = []
                for item in context["items"]:
                    text = item["text"]
                    if "多个运算符" in text:
                        reply = {"action": "recommend", "basis_ids": ["IDEA"],
                                 "resolution": "首版一道算式只允许一个运算符。",
                                 "reason": "可先验收加减乘除，不引入额外语法。",
                                 "verify_by": "执行单一四则运算，并验证超范围输入有明确提示。"}
                    elif "预算上限" in text:
                        reply = {"action": "human", "basis_ids": ["C-0"],
                                 "why_user": "只有项目委托方知道本次审批通过的预算。",
                                 "impact": "预算数字决定能否采购验收设备。",
                                 "fields": [{"key": "procurement.budget",
                                             "impact": "判断设备采购能否进入首版。"}],
                                 "questions": [{"text": "校方审批的设备采购预算上限是多少元？"}]}
                    elif "优先级" in text:
                        reply = {"action": "defer", "reason": "若以后支持组合算式再验证优先级。"}
                    else:
                        reply = {"action": "human", "basis_ids": ["IDEA"],
                                 "why_user": "只有委托方能决定组合算式是否属于课堂演示范围。",
                                 "impact": "缺少答复就无法确定课堂演示的真实范围。",
                                 "questions": [{"text": "若支持组合算式"}]}
                    replies.append({"id": item["id"], **reply})
                return {"items": replies}

        board = Blackboard("做一个只用 Python 标准库的命令行计算器，支持加减乘除。",
                           ["是否采购设备须遵守校方审批的预算上限。"])
        scope = board.add_question("一道算式是否允许包含多个运算符？", source="diverge")
        fragment = board.add_question("首版是否需要支持组合算式？", source="respond")
        later = board.add_question("若支持组合算式，采用什么优先级和括号规则？",
                                   source="review", blocking=True)
        research = board.add_question("待用户验证：目标用户常用哪些算式？",
                                      source="synthesizer", blocking=True)
        budget = board.add_question("校方审批的设备采购预算上限是多少元？",
                                    source="clarify", blocking=True)
        with TemporaryDirectory() as folder:
            ledger = GateLedger(Path(folder) / "gate.json")
            triage_questions(board)
            prepare_human_gate(board, Reviewer(), EventLog(), ledger=ledger)
            triage_questions(board)
            self.assertEqual(scope["owner"], "system:recommendation")
            self.assertEqual([row["triage"] for row in (fragment, later, research)],
                             ["advisory", "advisory", "advisory"])
            self.assertEqual(ledger.failures(), [])
            items = _pending_items(board, {})
            self.assertEqual([item["text"] for item in items], [budget["text"]])
            self.assertEqual(items[0]["if_undecided"], "判断设备采购能否进入首版。")
            self.assertTrue(ledger.is_covered(scope["id"]))
            snapshot = build(board.idea, board=board, include_candidates=False)
            notes = [row for row in snapshot.items
                     if row["source"].get("actor") == "system:recommendation"]
            self.assertEqual([(row["type"], row["priority"]) for row in notes], [("open", "should")])
            apply_gate_answers(board, {items[0]["id"]: "500 元"})
            require_resolved_blockers(board)

    def test_same_decision_field_is_only_asked_once(self):
        original = ("校方要求的记录留存期限是多少天？", "校方要求的记录留存期限为几天？")

        class Reviewer(MockAgent):
            def respond(self, stage, role, context):
                return {"items": [{"id": item["id"], "action": "human",
                                   "fields": [{"key": "record.retention"}],
                                   "questions": [{"text": item["text"]}]}
                                  for item in context["items"]]}

        board = Blackboard("归档记录", [])
        for text in original:
            board.add_question(text, source="review", blocking=True)
        prepare_human_gate(board, Reviewer(), EventLog())
        items = _pending_items(board, {})
        self.assertEqual(len(items), 1)
        apply_gate_answers(board, {items[0]["id"]: "90 天"})
        require_resolved_blockers(board)
        self.assertTrue(all("90 天" in row["resolution"] for row in board.open_questions))

    def test_question_aliases_and_serialized_objects_keep_explicit_false(self):
        agent = LLMAgent(api_key="fixture", model="stub")
        source = [
            {"question": "哪类记录可以导出？", "blocking": False},
            "{'question': '导出后是否通知？', 'blocking': false}",
            '{"prompt": "保留哪些字段？", "blocking": false}',
            {"content": "可使用哪些模板？"}, {"title": "标签是否公开？"},
            {"question": "无效", "blocking": "false"},
        ]
        result = agent._postprocess("clarify", role_card("ba"), {}, {"questions": source})
        board = Blackboard("导出工单", [])
        board.add_role_output(result, role_id="ba", stage="clarify")
        self.assertEqual(len(board.open_questions), 5)
        self.assertTrue(all(row["blocking"] is False for row in board.open_questions[:3]))
        self.assertEqual(board.open_questions[1]["text"], "导出后是否通知？")
        self.assertTrue(result["question_diagnostics"])
        synthesis_result = agent._normalize_synthesis({"open_questions": source}, set())
        self.assertEqual(synthesis_result["open_questions"][0], result["questions"][0])
        self.assertIn("question_diagnostics", synthesis_result)

    def test_later_batch_merges_into_existing_card_and_reuses_prior_answer(self):
        class Reviewer(MockAgent):
            calls = 0

            def respond(self, stage, role, context):
                self.calls += 1
                outputs = []
                for item in context["items"]:
                    if item["id"] == duplicate["id"]:
                        card = next(card for card in context["pending_cards"]
                                    if card["text"] == "归档文件格式应该选哪种？")
                        outputs.append(dict(id=item["id"], action="merge", target_id=card["id"]))
                    elif item["id"] == later["id"]:
                        fact = next(fact for fact in context["answered_questions"]
                                    if fact["id"] == answered["id"])
                        outputs.append(dict(id=item["id"], action="resolved",
                                            resolution=fact["answer"], basis_ids=[fact["id"]]))
                    else:
                        outputs.append(dict(id=item["id"], action="human",
                                            questions=[{"text": item["text"], "options": []}]))
                return {"items": outputs}

        board = Blackboard("归档系统", [])
        answered = board.add_question("已归档订单应保留多少天？", source="clarify")
        board.resolve_question(answered["id"], "30天")
        first = board.add_question("归档文件格式应该选哪种？", source="review", blocking=True)
        for index in range(11):
            board.add_question(f"第{index}个队列需要启用哪些权限？", source="review", blocking=True)
        duplicate = board.add_question("归档文件的格式应该选择哪种？",
                                       source="review", blocking=True)
        later = board.add_question("已归档订单要保留几天？", source="review", blocking=True)
        agent = Reviewer()
        prepare_human_gate(board, agent, EventLog())
        self.assertEqual(agent.calls, 2)
        self.assertEqual(duplicate["duplicate_of"], first["gate_children"][0])
        self.assertFalse(duplicate.get("gate_children"))
        self.assertEqual(later["resolution"], "30天")
        self.assertEqual(later["resolution_basis_ids"], [answered["id"]])
        pending = _pending_items(board, {})
        with self.assertRaises(ContractError) as caught:
            require_resolved_blockers(board)
        missing = caught.exception.message.split("：", 1)[1].split("、")
        self.assertEqual(set(missing), {item["id"] for item in pending if item["blocking"]})
        apply_gate_answers(board, {item["id"]: "人工选定" for item in pending})
        require_resolved_blockers(board)

    def test_research_and_acceptance_organization_are_advisory(self):
        board = Blackboard("归档系统", [])
        for text in ("能否安排 3-5 人试用并收集首次输入截图？", "首版验收由谁负责？",
                     "预计每月调用几次？"):
            board.add_question(text, source="clarify", blocking=True)
        functional = board.add_question("首版是否支持离线归档？", source="review")
        triage_questions(board)
        self.assertTrue(all(not row["blocking"] for row in board.open_questions[:3]))
        self.assertFalse(functional["blocking"])
        self.assertEqual(functional["triage"], "needs_human_candidate")

    def test_pure_implementation_discussion_gets_an_audited_architecture_decision(self):
        class Architect(MockAgent):
            def respond(self, stage, role, context):
                item = context["items"][0]
                if not context.get("repair_errors"):
                    return {"items": [{"id": item["id"], "action": "discuss"}]}
                return {"items": [{"id": item["id"], "action": "engineering",
                                   "resolution": "归档工单采用独立缓存实现",
                                   "reason": "隔离查询状态，保持归档工单记录完整",
                                   "basis_ids": ["IDEA"]}]}

        board = Blackboard("归档工单记录必须完整", [])
        question = board.add_question("归档工单的缓存实现如何选择？", source="review", blocking=True)
        prepare_human_gate(board, Architect(), EventLog())
        require_resolved_blockers(board)
        self.assertEqual(_pending_items(board, {}), [])
        self.assertEqual(question["resolution_basis_ids"], ["IDEA"])
        self.assertEqual(board.decisions[-1]["decider"], "system:architecture")

    def test_review_rejects_merging_a_different_condition_or_overriding_a_constraint(self):
        with self.assertRaisesRegex(ContractError, "内容等价"):
            validate_review({"items": [{"id": "Q-002", "action": "merge", "target_id": "Q-001"}]},
                            {"items": [{"id": "Q-002", "text": "归档成功后导出是否重试？"}],
                             "pending_cards": [{"id": "Q-001", "text": "归档失败后导出是否重试？"}],
                             "evidence": {}})
        with self.assertRaisesRegex(ContractError, "内容等价"):
            validate_review({"items": [{"id": "Q-002", "action": "merge", "target_id": "Q-001"}]},
                            {"items": [{"id": "Q-002", "text": "归档记录应保留多少天？"}],
                             "pending_cards": [{"id": "Q-001", "text": "备份记录应保留多少天？"}],
                             "evidence": {}})
        with self.assertRaisesRegex(ContractError, "按原文裁决"):
            validate_review({"items": [{"id": "Q-001", "action": "engineering",
                                         "basis_ids": ["IDEA"], "reason": "隔离缓存",
                                         "resolution": "归档工单采用独立缓存实现"}]},
                            {"items": [{"id": "Q-001", "text": "归档工单的缓存实现如何选择？"}],
                             "evidence": {"IDEA": "必须为归档工单采用共享缓存实现"}})

    def test_batch_repair_stays_within_twelve_calls_for_48_blockers(self):
        class Broken(MockAgent):
            calls = 0

            def respond(self, stage, role, context):
                self.calls += 1
                return {"items": []}

        board, agent = Blackboard("归档系统", []), Broken()
        for index in range(220):
            board.add_question(f"第{index}组归档字段怎样确定？", source="review", blocking=index < 48)
        prepare_human_gate(board, agent, EventLog())
        self.assertEqual(agent.calls, 4)
        self.assertEqual(_pending_items(board, {}), [])
        self.assertEqual(sum(row.get("triage") == "technical_error"
                             for row in board.open_questions), 48)
        self.assertFalse(any(row.get("triage") == "technical_deferred"
                             for row in board.open_questions))
        self.assertTrue(all(row.get("review_error") for row in board.open_questions
                            if row.get("triage") == "technical_error"))
        with self.assertRaises(ContractError) as failure:
            require_resolved_blockers(board)
        self.assertEqual(failure.exception.code, "TECHNICAL_ERROR")

    def test_nonblocking_internal_questions_do_not_spend_review_calls(self):
        class Reviewer(MockAgent):
            calls = 0

            def respond(self, stage, role, context):
                self.calls += 1
                return {"items": []}

        board = Blackboard("归档系统", [])
        for index in range(100):
            row = board.add_question(f"内部模块 {index} 的实现应选哪种方案？", source="review")
            row["triage"] = "needs_discussion"
        agent = Reviewer()
        prepare_human_gate(board, agent, EventLog())
        self.assertEqual(agent.calls, 0)
        self.assertEqual(len(board.open_questions), 100)

    def test_merge_accepts_verbose_discussion_question_into_concise_card(self):
        result = validate_review(
            {"items": [{"id": "Q-002", "action": "merge", "target_id": "Q-001"}]},
            {"items": [{"id": "Q-002", "text": "首版是否接受“仅支持整数、不支持负数和小数”作为明确限制？如果不接受，负号如何定义？"}],
             "pending_cards": [{"id": "Q-001", "text": "算式里的数字需要支持小数和负数吗？"}],
             "evidence": {}},
        )
        self.assertEqual(result["items"][0]["target_id"], "Q-001")

    def test_final_gate_rejects_deferred_discuss_and_commits_retry_merge(self):
        class RetryingReviewer(MockAgent):
            def respond(self, stage, role, context):
                item = context["items"][0]
                if not context.get("repair_errors"):
                    return {"items": [{"id": item["id"], "action": "discuss"}]}
                return {"items": [{"id": item["id"], "action": "merge",
                                   "target_id": context["pending_cards"][0]["id"]}]}

        board = Blackboard("命令行工具", [])
        card = board.add_question("目标平台是否包含 Windows 终端？", source="discussion", blocking=True)
        card.update(human_ready=True, options=[])
        dup = board.add_question("目标平台是否包含 Windows cmd/PowerShell？若包含，引号与通配符由谁处理？",
                                 source="respond", blocking=True)
        prepare_human_gate(board, RetryingReviewer(), EventLog(), final=True)
        self.assertEqual(dup.get("duplicate_of"), card["id"])
        self.assertFalse(dup.get("repair_fallback"))

