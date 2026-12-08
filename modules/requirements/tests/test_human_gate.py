"""人工面板只收集可理解的业务决定，技术未决不得伪装已解决。"""
import unittest
import tempfile

from ideaflow.agents import MockAgent
from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.human_gate import prepare_human_gate, apply_gate_answers, validate_review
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
    def test_unresolved_technical_blocker_is_visible_as_free_text(self):
        board = Blackboard('处理库存规则', ['允许从标准输入读取数据'])
        row = board.add_question('argv 和 stdin 的输入优先级是什么？', source='critique', blocking=True)
        prepare_human_gate(board, MockAgent(), EventLog())
        items = _pending_items(board, {})
        self.assertEqual([item["id"] for item in items], [row["id"]])
        self.assertEqual(items[0]["options"], [])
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
        objection = {'id': 'OBJ-001', 'text': '命令行的使用场景尚不清楚', 'status': 'open', 'severity': 'blocking'}
        board.objections.append(objection)
        prepare_human_gate(board, ReviewAgent(), EventLog())
        items = _pending_items(board, {})
        apply_gate_answers(board, {items[0]['id']: '管理员'})
        self.assertEqual(objection['status'], 'open')
        apply_gate_answers(board, {items[1]['id']: '十条'})
        self.assertEqual(objection['status'], 'resolved')
        self.assertEqual(objection['outcome'], 'human')

    def test_invalid_review_still_exposes_blocker(self):
        class Broken(MockAgent):
            def respond(self, *args):
                raise RuntimeError('unavailable')
        board = Blackboard('库存规则', [])
        row = board.add_question('数据库协议应该如何选择？', source='critique', blocking=True)
        prepare_human_gate(board, Broken(), EventLog())
        self.assertEqual([item["id"] for item in _pending_items(board, {})], [row["id"]])
        self.assertIsNone(row['resolution'])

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
        row = board.add_question('是否读取 stdin？', source='critique', blocking=True)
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
        self.assertEqual(result['reason'], 'internal_discussion')
        self.assertEqual(consensus_from(board, result)['state'], 'no_consensus')

    def test_pipeline_discusses_technical_question_before_human_gate(self):
        class TechnicalAgent(MockAgent):
            stages = []

            def respond(self, stage, role, context):
                self.stages.append(stage)
                if stage == 'clarify':
                    return {'role': role.id, 'claims': [], 'assumptions': [], 'objections': [],
                            'questions': ['应该从 stdin 还是 argv 导入库存？']}
                if stage == 'human_review':
                    return {'items': [{'id': r['id'], 'action': 'resolved',
                                      'resolution': '按要求从标准输入导入库存', 'basis_ids': ['C-0']}
                                     for r in context['items']]}
                return super().respond(stage, role, context)

        agent = TechnicalAgent()
        shown = []
        with tempfile.TemporaryDirectory() as folder:
            result = run('批量导入库存', constraints=['必须从标准输入读取库存'], agent=agent,
                         out_dir=folder, await_answers=True,
                         answer_gate=lambda items: shown.extend(items) or {r['id']: '管理员' for r in items})
        original = result.board.open_questions[0]
        self.assertEqual(original['resolution'], '按要求从标准输入导入库存')
        self.assertFalse(any('stdin' in r['text'] or 'argv' in r['text'] for r in shown))
        self.assertIn('respond', agent.stages)
        self.assertEqual(original['owner'], 'system:discussion')
