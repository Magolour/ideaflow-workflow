"""人工面板只收集可理解的业务决定，技术未决不得伪装已解决。"""
import unittest
import tempfile

from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.human_gate import is_compound_question, prepare_human_gate, apply_gate_answers, validate_review
from ideaflow.triage import triage_questions
from ideaflow.pipeline import _pending_items, run
from ideaflow.convergence import evaluate_termination, consensus_from


class ReviewAgent(MockAgent):
    def respond(self, stage, role, context):
        if stage != 'human_review':
            return super().respond(stage, role, context)
        return {'items': [{'id': row['id'], 'action': 'human', 'questions': [
            {'text': '谁会使用这个工具？', 'options': []},
            {'text': '每次通常处理多少条任务？', 'options': []},
        ]} for row in context['items']]}


class HumanGateTest(unittest.TestCase):
    def test_resolved_can_quote_multiple_statements_from_one_source(self):
        context = {"items": [{"id": "Q-001", "text": "订单保留多少天，过期后如何处理？"}],
                   "evidence": {"IDEA": "订单保留30天。通知发送7次；过期后自动归档。"}}
        row = {"id": "Q-001", "action": "resolved", "basis_ids": ["IDEA"],
               "resolution": "订单保留30天；过期后自动归档。"}
        validate_review({"items": [row]}, context)

    def test_combined_quotes_still_require_verified_consistent_evidence(self):
        context = {"items": [{"id": "Q-001", "text": "订单保留多少天？"}],
                   "evidence": {"IDEA": "订单保留30天。通知发送7次；过期后自动归档。待定。",
                                "C-0": "每天生成报表"}}
        row = {"id": "Q-001", "action": "resolved", "basis_ids": ["IDEA"]}
        for quote in ("订单保留30天；过期后自动删除", "订单保留30天；到期自动归档",
                      "订单保留30天；每天生成报表", "通知发送7次；过期后自动归档",
                      "订单保留30天；待定", "订单保留30天；过期后自动归档？"):
            with self.subTest(quote=quote), self.assertRaises(ContractError):
                validate_review({"items": [dict(row, resolution=quote)]}, context)
        context["evidence"]["C-1"] = "订单保留60天"
        with self.assertRaises(ContractError):
            validate_review({"items": [dict(row, resolution="订单保留30天；过期后自动归档")]}, context)
        context["evidence"] = {"IDEA": "订单保留30天。订单保留60天"}
        with self.assertRaises(ContractError):
            validate_review({"items": [dict(row, resolution="订单保留30天；订单保留60天")]}, context)

    def test_final_discuss_is_invalid_for_questions_and_objections(self):
        for identifier in ("Q-001", "OBJ-001"):
            context = {"items": [{"id": identifier}], "final_gate": False}
            data = {"items": [{"id": identifier, "action": "discuss"}]}
            validate_review(data, context)
            context["final_gate"] = True
            with self.assertRaisesRegex(ContractError, "禁止 discuss"):
                validate_review(data, context)

    def test_final_discuss_retry_explains_valid_actions(self):
        class RetryAgent(ReviewAgent):
            def respond(self, stage, role, context):
                if "repair_errors" in context:
                    self.errors = context["repair_errors"]
                    return super().respond(stage, role, context)
                return {"items": [{"id": item["id"], "action": "discuss"}
                                  for item in context["items"]]}

        board = Blackboard("处理库存规则", [])
        board.objections.append({"id": "OBJ-001", "text": "谁使用这个工具？",
                                 "status": "open", "severity": "blocking"})
        agent = RetryAgent()
        prepare_human_gate(board, agent, EventLog(), final=True)
        for token in ("最终门", "OBJ-", "禁止", "discuss", "resolved", "engineering", "human"):
            self.assertIn(token, agent.errors["OBJ-001"])
        self.assertTrue(_pending_items(board, {}))

    def test_technical_blocker_is_deferred_at_the_preliminary_gate(self):
        board = Blackboard('处理库存规则', ['允许从标准输入读取数据'])
        row = board.add_question('argv 和 stdin 的输入优先级是什么？', source='critique', blocking=True)
        prepare_human_gate(board, MockAgent(), EventLog(), final=False)
        items = _pending_items(board, {})
        self.assertEqual(items, [])
        self.assertIsNone(row['resolution'])
        self.assertTrue(row['blocking'])

    def test_compound_question_is_split_and_all_answers_propagate(self):
        board = Blackboard('处理库存规则', [])
        row = board.add_question('目标用户是人还是脚本调用方，主要使用场景是 shell 嵌入还是 CI 检查？', source='critique', blocking=True)
        prepare_human_gate(board, ReviewAgent(), EventLog())
        items = _pending_items(board, {})
        self.assertEqual(len(items), 2)
        self.assertTrue(all(i['options'] == [] for i in items))
        apply_gate_answers(board, {items[0]['id']: '仓库管理员'})
        self.assertIsNone(row['resolution'])
        apply_gate_answers(board, {items[1]['id']: '每天一百条'})
        self.assertIn('仓库管理员', row['resolution'])
        self.assertIn('每天一百条', row['resolution'])
        self.assertEqual(row['owner'], 'human')

    def test_objection_is_closed_only_after_all_business_answers(self):
        board = Blackboard('处理库存规则', [])
        objection = {'id': 'OBJ-001', 'text': '谁使用这个工具，通常一次处理多少条任务？', 'status': 'open', 'severity': 'blocking'}
        board.objections.append(objection)
        prepare_human_gate(board, ReviewAgent(), EventLog())
        items = _pending_items(board, {})
        apply_gate_answers(board, {items[0]['id']: '管理员'})
        self.assertEqual(objection['status'], 'open')
        apply_gate_answers(board, {items[1]['id']: '十条'})
        self.assertEqual(objection['status'], 'resolved')
        self.assertEqual(objection['outcome'], 'human')

    def test_invalid_review_becomes_technical_error_not_human_question(self):
        class Broken(MockAgent):
            def respond(self, *args):
                raise RuntimeError('unavailable')
        board = Blackboard('库存规则', [])
        row = board.add_question('数据库协议应该如何选择？', source='critique', blocking=True)
        events = EventLog()
        prepare_human_gate(board, Broken(), events)
        self.assertEqual(_pending_items(board, {}), [])
        self.assertEqual(row['triage'], 'technical_error')
        self.assertIn('gate_item_failed', {event['action'] for event in events.events})
        self.assertIsNone(row['resolution'])

    def test_authoritative_business_rule_is_resolved_during_clarify(self):
        class EvidenceAgent(MockAgent):
            def respond(self, stage, role, context):
                return {"items": [{"id": i["id"], "action": "resolved",
                                   "resolution": "除零写入 stderr，非零退出",
                                   "basis_ids": ["IDEA"]} for i in context["items"]]}

        board = Blackboard("除零写入 stderr，非零退出", [])
        board.stage = "clarify"
        row = board.add_question("除零错误应输出到哪里，退出码怎么定义？", source="clarify")
        triage_questions(board)
        self.assertTrue(row["blocking"])
        self.assertFalse(row.get("human_ready"))
        prepare_human_gate(board, EvidenceAgent(), EventLog())
        self.assertEqual(row["resolution"], board.idea)
        self.assertEqual(row["resolution_basis_ids"], ["IDEA"])
        self.assertEqual(triage_questions(board)["summary"]["resolved"], 1)
        self.assertEqual(_pending_items(board, {}), [])

    def test_review_batches_are_bounded_and_mirrored_child_does_not_alias_parent(self):
        class BatchAgent(MockAgent):
            sizes = []

            def respond(self, stage, role, context):
                self.sizes.append(len(context["items"]))
                return {"items": [{"id": row["id"], "action": "human", "questions": [
                    {"text": row["text"], "options": []}]} for row in context["items"]]}

        board, agent = Blackboard("批量导出", []), BatchAgent()
        for index in range(17):
            board.add_question(f"第{index}组记录保留多少条？", source="review", blocking=True)
        checkpoints = []
        prepare_human_gate(board, agent, EventLog(), persist=lambda: checkpoints.append(
            sum(bool(row.get("gate_children")) for row in board.open_questions)))
        self.assertEqual(agent.sizes, [12, 5])
        self.assertEqual(checkpoints, list(range(1, 18)))
        items = _pending_items(board, {})
        self.assertEqual(len(items), 17)
        self.assertTrue(all(item["blocking"] for item in items))

    def test_partial_review_commits_good_rows_and_bounds_single_item_retries(self):
        from ideaflow.pipeline import require_resolved_blockers

        class Partial(MockAgent):
            batches = []

            def respond(self, stage, role, context):
                identifiers = [row["id"] for row in context["items"]]
                self.batches.append(identifiers)
                return {"items": [
                    {"id": identifier, "action": "human", "questions": [
                        {"text": "argv 与 CI 应如何取舍？" if identifier == bad["id"]
                         else "命令行表达式应返回哪个退出码？", "options": []}]}
                    for identifier in identifiers
                ]}

        board = Blackboard("明确命令行、表达式与退出码要求", [])
        bad = board.add_question("复核 argv 接入条件", source="review", blocking=True)
        good = board.add_question("明确运行行为", source="review", blocking=True)
        agent, events = Partial(), EventLog()
        prepare_human_gate(board, agent, events)
        self.assertEqual(agent.batches, [[bad["id"], good["id"]], [bad["id"]], [bad["id"]]])
        self.assertEqual(bad["triage"], "technical_error")
        self.assertTrue(bad["review_error"])
        self.assertIn("gate_item_failed", {event["action"] for event in events.events})
        self.assertEqual([item["id"] for item in _pending_items(board, {})],
                         [*good["gate_children"]])
        with self.assertRaisesRegex(ContractError, bad["id"]):
            require_resolved_blockers(board)

    def test_existing_but_unrelated_or_contradictory_basis_is_rejected(self):
        context = {"items": [{"id": "Q-001", "text": "订单保留多少天？"}],
                   "evidence": {"IDEA": "订单保留30天", "C-0": "通知发送7次"}}
        for basis, resolution in (("C-0", "通知发送7次"), ("IDEA", "订单保留7天")):
            with self.subTest(basis=basis), self.assertRaises(ContractError):
                validate_review({"items": [{"id": "Q-001", "action": "resolved",
                                            "resolution": resolution, "basis_ids": [basis]}]}, context)

    def test_invalid_options_and_unfounded_resolutions_are_rejected(self):
        context = {'items': [{'id': 'Q-001'}], 'evidence': {'IDEA': '库存规则'}}
        for options in (['最小范围', '完整范围'], ['终端用户', '非技术用户'], ['stdin', 'argv'], ['仓库管理员', '仓库管理员']):
            with self.subTest(options=options), self.assertRaises(ContractError):
                validate_review({'items': [{'id': 'Q-001', 'action': 'human', 'questions': [
                    {'text': '谁来使用？', 'options': options}]}]}, context)
        with self.assertRaises(ContractError):
            validate_review({'items': [{'id': 'Q-001', 'action': 'resolved', 'resolution': '仅用标准库', 'basis_ids': ['FAKE']}]}, context)

    def test_internal_resolution_is_project_based_and_logged(self):
        class Resolved(MockAgent):
            def respond(self, stage, role, context):
                return {'items': [{'id': r['id'], 'action': 'resolved',
                                   'resolution': '按明确要求从标准输入读取数据', 'basis_ids': ['C-0']}
                                  for r in context['items']]}
        board = Blackboard('批量库存导入', ['从标准输入读取数据'])
        row = board.add_question('是否读取标准输入（stdin）？', source='critique', blocking=True)
        board.stage = 'respond'
        prepare_human_gate(board, Resolved(), EventLog())
        self.assertEqual(row['resolution'], '按明确要求从标准输入读取数据')
        self.assertEqual(board.decisions[-1]['reason'], '依据：C-0')
        self.assertEqual(_pending_items(board, {}), [])

    def test_unresolved_internal_blocker_prevents_consensus(self):
        board = Blackboard('库存规则', [])
        row = board.add_question('数据库协议如何选择？', source='critique', blocking=True)
        prepare_human_gate(board, MockAgent(), EventLog())
        result = evaluate_termination(board, max_rounds=1, threshold=0)
        self.assertEqual(result['reason'], 'human_decision')
        self.assertEqual(consensus_from(board, result)['state'], 'no_consensus')
        self.assertTrue(_pending_items(board, {}))

    def test_stdout_and_stderr_are_not_equivalent(self):
        context = {"items": [{"id": "Q-001", "text": "错误输出到哪里？"}],
                   "evidence": {"IDEA": "错误输出到 stdout"}}
        with self.assertRaises(ContractError):
            validate_review({"items": [{"id": "Q-001", "action": "resolved",
                                        "resolution": "错误输出到 stderr",
                                        "basis_ids": ["IDEA"]}]}, context)

    def test_positive_and_negative_are_not_equivalent(self):
        context = {"items": [{"id": "Q-001", "text": "首版是否支持负数？"}],
                   "evidence": {"IDEA": "必须支持负数"}}
        with self.assertRaises(ContractError):
            validate_review({"items": [{"id": "Q-001", "action": "resolved",
                                        "resolution": "不必支持负数",
                                        "basis_ids": ["IDEA"]}]}, context)

    def test_single_decision_with_comma_is_not_treated_as_compound(self):
        context = {"items": [{"id": "Q-001", "text": "库存规则，按标准库实现？"}],
                   "evidence": {"IDEA": "库存规则只用标准库"}}
        result = validate_review({"items": [{"id": "Q-001", "action": "human", "questions": [
            {"text": "是否只用标准库？", "options": []}]}]}, context)
        self.assertEqual("human", result["items"][0]["action"])

    def test_empty_clarify_is_allowed(self):
        from ideaflow.agents import LLMAgent
        agent = LLMAgent(api_key="fixture", model="stub")
        result = agent._postprocess("clarify", __import__("ideaflow.roles", fromlist=["role_card"]).role_card("ba"),
                                    {}, {"questions": []})
        self.assertEqual(result["questions"], [])

    def test_paraphrased_decision_is_not_silently_reused(self):
        class EvidenceAgent(MockAgent):
            def respond(self, stage, role, context):
                return {"items": [{"id": item["id"], "action": "resolved",
                                   "resolution": "写入 stderr，返回非零退出码",
                                   "basis_ids": ["IDEA"]} for item in context["items"]]}

        board = Blackboard("向标准错误输出提示，并以非零状态结束", [])
        board.stage = "clarify"
        row = board.add_question("错误应输出到哪里，退出码怎么定义？", source="clarify")
        triage_questions(board)
        prepare_human_gate(board, EvidenceAgent(), EventLog())
        self.assertIsNone(row["resolution"])
        self.assertEqual("technical_error", row["triage"])

    def test_compound_question_with_one_child_keeps_missing_field_open(self):
        from pathlib import Path

        from ideaflow.gate_ledger import GateLedger

        class OneChild(MockAgent):
            def respond(self, stage, role, context):
                return {"items": [{"id": row["id"], "action": "human",
                                   "questions": [{"text": "浮点结果怎样显示？",
                                                  "options": []}]}
                                  for row in context["items"]]}

        board = Blackboard("计算器", [])
        row = board.add_question("浮点结果怎样显示，除零怎样处理？", source="review", blocking=True)
        with tempfile.TemporaryDirectory() as folder:
            ledger = GateLedger(Path(folder) / "gate.json")
            prepare_human_gate(board, OneChild(), EventLog(), ledger=ledger)
            fields = ledger.item(row["id"])["fields"]
            self.assertGreaterEqual(len(fields), 2)
            self.assertFalse(ledger.is_covered(row["id"]))

    def test_divergence_context_is_frozen_and_excludes_internal_errors(self):
        from ideaflow.pipeline import _diverge_context

        context = _diverge_context("计算器", ["标准库"], [
            {"id": "DEC-001", "scope": "范围", "choice": "只做 CLI",
             "reason": "人工决定", "decider": "human", "triage": "internal"}])
        self.assertNotIn("open_questions", context)
        self.assertEqual(context["decisions"][0]["choice"], "只做 CLI")
        self.assertNotIn("triage", context["decisions"][0])

    def test_discussion_context_keeps_explicit_references_and_related_claims(self):
        from ideaflow.human_gate import _discussion_context

        board = Blackboard("交付业务系统")
        board.claims = [
            {"id": "CLM-001", "text": "设备预约失败后提示用户修改时段"},
            {"id": "CLM-002", "text": "建立历史归档目录"},
            {"id": "CLM-003", "text": "检查发票税费"},
            {"id": "CLM-004", "text": "审查预算"},
        ]
        board.add_decision(scope="归档", choice="每周保存历史记录", reason="维护", based_on=["CLM-002"])
        items = [{"text": "设备预约失败如何提示？"},
                 {"text": "复核DEC-001的归档决定", "integrity_claim": "CLM-002"}]
        compact = _discussion_context(board, items, limit=3)
        self.assertEqual(set(compact["discussion_evidence"]), {"CLM-001", "CLM-002", "DEC-001"})

    def test_pipeline_discusses_technical_question_before_human_gate(self):
        class TechnicalAgent(MockAgent):
            stages = []

            def respond(self, stage, role, context):
                self.stages.append(stage)
                if stage == 'clarify':
                    return {'role': role.id, 'claims': [], 'assumptions': [], 'objections': [],
                            'questions': ['应该从标准输入（stdin）还是 argv 读取库存？']}
                if stage == 'human_review':
                    return {'items': [{'id': r['id'], 'action': 'resolved',
                                      'resolution': '必须从标准输入读取库存', 'basis_ids': ['C-0']}
                                     for r in context['items']]}
                return super().respond(stage, role, context)

        agent = TechnicalAgent()
        shown = []
        with tempfile.TemporaryDirectory() as folder:
            result = run('批量导入库存', constraints=['必须从标准输入读取库存'], agent=agent,
                         out_dir=folder, await_answers=True,
                         answer_gate=lambda items: shown.extend(items) or {r['id']: '管理员' for r in items})
        original = result.board.open_questions[0]
        self.assertEqual(original['resolution'], '必须从标准输入读取库存')
        self.assertFalse(any('stdin' in r['text'] or 'argv' in r['text'] for r in shown))
        self.assertIn('respond', agent.stages)
        self.assertEqual(original['owner'], 'system:discussion')

    def test_alternative_question_with_comma_is_not_compound(self):
        self.assertFalse(is_compound_question('这个计算器需要支持带小数的运算，还是只处理整数？'))
        self.assertTrue(is_compound_question('谁负责验收，什么时候上线？'))
