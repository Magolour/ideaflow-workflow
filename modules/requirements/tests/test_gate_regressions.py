import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from ideaflow.blackboard import Blackboard, EventLog
from ideaflow.contracts import ContractError
from ideaflow.gate_ledger import GateLedger, unmapped_clauses
from ideaflow.human_gate import FINAL_REPAIR, ROW_RETRIES
from ideaflow.human_gate import apply_gate_answers, gate_cover_from_answers, prepare_human_gate, validate_review
from ideaflow.pipeline import _pending_items
from ideaflow.triage import merge_duplicates


class GateRegressions(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = GateLedger(Path(folder.name) / 'gate_ledger.json')
        self.board = Blackboard('计算工具', [])

    def question(self, text, question_id=None):
        return self.board.add_question(text, source='review', blocking=True, question_id=question_id)

    def test_e1_13_14_calculator_resolutions(self):
        powers = '首版遇到幂运算时，应如何处理？'
        errors = '计算器遇到哪些输入错误时，必须给出提示？'
        answers = {
            'Q-003': ('你希望工具支持哪些运算和数学函数？', '仅支持加减乘除、括号和小数'),
            'Q-085': ('小数之外，计算器还需要接受哪些数字写法？', '还接受负数'),
            'Q-087': ('首版输入负数时，应如何处理？', '支持负数计算'),
            'Q-088': (powers, '清楚提示该运算不受支持'),
            'Q-103': (powers, '不支持并提示该运算不可用'),
            'Q-104': ('人工裁决：一元负号是否纳入首版？', '纳入首版，支持一元正负号（如 -3、+5、-(1+2)）'),
            'Q-115': ('关于「是否支持一元负号、科学计数法及会话内最近结果引用」：采用何种语法？',
                      '支持一元正负号（如 -3、+5），不支持科学计数法，不支持隐式乘法，使用 ans 引用最近 1 条成功结果'),
            'Q-105': ('一元负号需确定语法和验收用例？', '支持标准一元正负号前缀语法，如 -3+5、+2.5、-(1+2)*3，遵循乘除和括号优先'),
            'Q-096': (errors, '除以零、括号不匹配、非法字符、空输入、语法错误及隐式乘法（如 2(3+4)）'),
            'Q-100': (errors, '除以零、表达式格式错误、非法字符和括号不匹配')}
        for identifier, text, refs in [
                ('Q-020', '首版必须支持哪些运算符和表达式形式？', ['Q-003']),
                ('Q-039', '首版是否支持一元负号？', ['Q-104']),
                ('Q-040', '首版是否明确不支持幂运算？', ['Q-088', 'Q-103']),
                ('Q-065', 'Q-026 尚未确定错误提示覆盖范围、定位信息和格式；建议首版至少验收除零、语法错误、非法字符及括号不匹配。', ['Q-096', 'Q-100']),
                ('Q-079', '工具是否需要支持加减乘除、括号和小数？', ['Q-003'])]:
            context = dict(items=[dict(id=identifier, text=text)],
                           evidence={key: pair[1] for key, pair in answers.items()},
                           evidence_scope={key: pair[0] for key, pair in answers.items()})
            for ref in refs:
                with self.subTest(item=identifier, source=ref):
                    row = dict(id=identifier, action='resolved', basis_ids=[ref], resolution=answers[ref][1])
                    validate_review(dict(items=[row]), context)

    def test_conflicts_compare_the_same_subject(self):
        for question, answer, other, conflict in [
                ('首版是否支持一元负号？', '支持一元正负号', '支持科学计数法，不支持一元正负号', True),
                ('首版是否支持一元负号？', '支持一元正负号', '不支持一元正负号', True),
                ('首版是否支持一元负号？', '支持一元正负号，不支持科学计数法', '支持一元正负号', False),
                ('工期多少天？', '工期 3 天', '工期 3 天，保修期 7 天', False),
                ('工期多少天？', '工期 3 天', '保修期 7 天；工期 3 天', False),
                ('工期多少天？', '工期 3 天', '保修期 3 天；工期 7 天', True),
                ('工期多少天？', '工期 3 天', '工期 7 天', True)]:
            with self.subTest(other=other):
                context = dict(items=[dict(id='Q-001', text=question)], evidence={'Q-002': answer, 'Q-003': other},
                               evidence_scope={'Q-002': question, 'Q-003': question})
                review = dict(items=[dict(id='Q-001', action='resolved', basis_ids=['Q-002'], resolution=answer)])
                if conflict:
                    with self.assertRaisesRegex(ContractError, '已确认依据之间可能冲突'):
                        validate_review(review, context)
                else:
                    validate_review(review, context)

    def test_e1_13_short_conflicts_and_old_basis(self):
        for heading, answer, other in [('首版是否支持幂运算？', '支持', '不支持'),
                                       ('记录保留多少天？', '3 天', '7 天')]:
            context = dict(items=[dict(id='Q-001', text=heading)], evidence={'Q-002': answer, 'OBJ-003': other},
                           evidence_scope={'Q-002': heading, 'OBJ-003': heading})
            row = dict(id='Q-001', action='resolved', basis_ids=['Q-002'], resolution=answer)
            with self.assertRaisesRegex(ContractError, '冲突'):
                validate_review(dict(items=[row]), context)
            context['evidence']['IDEA'] = answer
            with self.assertRaisesRegex(ContractError, '不一致'):
                validate_review(dict(items=[dict(row, basis_ids=['IDEA'])]), context)

    def test_e1_14_shared_request_across_parents_and_retry(self):
        text = '计算器遇到哪些输入错误时，必须给出提示？'
        agent = Mock()
        parents = []
        for index, prefix in enumerate(['', '请问，', '您希望']):
            parent = self.question(f'计算器遇到哪些输入错误时必须给出提示（场景{index}）？')
            parents.append(parent)
            agent.respond.return_value = dict(items=[dict(id=parent['id'], action='human', questions=[
                dict(text=prefix + text, options=['除以零', f'非法字符{index}'])])])
            prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
            if index == 0:
                child = parent['gate_children'][0]
            self.assertEqual(parent['gate_children'], [child])
            if index == 1:
                self.assertEqual(len(self.ledger.pending_requests()), 1)
                apply_gate_answers(self.board, {child: '除以零'})
                gate_cover_from_answers(self.board, self.ledger)
                self.ledger = GateLedger.load(self.ledger.path)
        self.assertEqual(len(self.ledger.data['requests']), 1)
        self.assertFalse(_pending_items(self.board, {}))
        for parent in parents:
            self.assertTrue(self.ledger.is_covered(parent['id']))

    def test_q065_joint_answers_require_exact_related_contributions(self):
        question = '尚未确定错误提示覆盖范围、定位信息和格式；建议首版至少验收除零、语法错误、非法字符及括号不匹配。'
        coverage = '错误提示覆盖除零、语法错误、非法字符及括号不匹配'
        location = '错误提示按固定格式给出定位信息'
        context = dict(items=[dict(id='Q-065', text=question)],
                       evidence={'Q-096': coverage, 'Q-097': location, 'Q-098': '每天生成报表'},
                       evidence_scope={'Q-096': '错误提示覆盖哪些情况？', 'Q-097': '错误提示的定位信息和格式是什么？',
                                       'Q-098': '何时生成报表？'})
        refs = ['Q-096', 'Q-097']
        quote = coverage + '；' + location
        row = dict(id='Q-065', action='resolved', basis_ids=refs, resolution=quote)
        validate_review(dict(items=[row]), context)
        for basis, text in [(refs + ['Q-098'], quote), (refs + ['Q-098'], quote + '；每天生成报表'),
                            (refs, quote + '；自动修复错误'), (refs, coverage + '；必须' + location)]:
            with self.subTest(text=text), self.assertRaises(ContractError):
                validate_review(dict(items=[dict(row, basis_ids=basis, resolution=text)]), context)

    def test_q076_only_repeated_external_engineering_delegates(self):
        text = '如果安全解析器无法在 3 天内完成，方案还剩下什么？是否考虑仅支持明确列出的运算符和括号？'
        review = dict(id='Q-076', action='engineering', basis_ids=['IDEA'],
                      resolution='解析器方案采用递归下降处理运算符和括号', reason='解析器便于分层维护')
        cases = [(True, review, True), (False, review, False), (True, dict(review, reason=''), False),
                 (True, dict(review, action='resolved'), False)]
        for index, (final, first, delegate) in enumerate(cases):
            with self.subTest(final=final, first=first):
                board = Blackboard('计算工具方案使用安全解析器处理运算符和括号', [])
                item = board.add_question(text, source='review', blocking=True, question_id='Q-076')
                ledger = GateLedger(self.ledger.path.with_name(f'gate-{index}.json'))
                agent = Mock()
                agent.respond.side_effect = [dict(items=[first])] + [dict(items=[review])] * ROW_RETRIES
                prepare_human_gate(board, agent, EventLog(), final=final, ledger=ledger)
                self.assertEqual(agent.respond.call_count, ROW_RETRIES + 1)
                if not delegate:
                    self.assertTrue(ledger.failures())
                    self.assertFalse(item.get('gate_children'))
                    continue
                for call in agent.respond.call_args_list[1:]:
                    hint = call.args[2]['repair_errors']['Q-076']
                    self.assertTrue(hint.startswith('本题涉及对外行为或功能范围，严禁再次使用 action="engineering"；'
                                                    '下一轮必须改用 action="resolved"（引用已确认范围答复）或 action="human"（提业务确认题）。'))
                self.assertFalse(ledger.failures())
                self.assertFalse(item.get('resolution'))
                child_id, = item['gate_children']
                self.assertEqual(ledger.data['requests'][child_id]['status'], 'pending')
                self.assertEqual([child['text'] for child in board.open_questions if child.get('human_ready')], [text])

    def test_e1_15_engineering_repair(self):
        item = self.question('如果安全解析器无法在 3 天内完成，方案还剩下什么？是否考虑仅支持明确列出的运算符和括号？', 'Q-076')
        agent = Mock()
        agent.respond.side_effect = [dict(items=[dict(id=item['id'], action='engineering')]),
                                     dict(items=[dict(id=item['id'], action='human', questions=[
                                         dict(text='首版是否仅支持列出的运算符和括号？')])])]
        prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
        hint = agent.respond.call_args.args[2]['repair_errors'][item['id']]
        self.assertIn(FINAL_REPAIR, hint)
        self.assertIn('运算符', hint)
        self.assertFalse(self.ledger.failures())
        self.assertTrue(item['gate_children'])

    def test_e1_09_math_and_actionable_repairs(self):
        item = self.question('是否确认支持一元正负号、拒绝隐式乘法，并采用乘除优先及括号优先？', 'Q-047')

        def review(text, options):
            return dict(items=[dict(id=item['id'], action='human', questions=[dict(text=text, options=options)])])

        text = '是否支持一元正负号和负数(-5)，拒绝写法(如 2(3+4))？'
        agent = Mock()
        agent.respond.side_effect = [review('是否使用parse(x)和线程？', []),
                                     review(text, ['使用_eval(ans)', '完整范围']),
                                     review(text, ['允许占位符(ans)', '拒绝隐式乘法 2(3+4)'])]
        prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
        for index, fragments in [(1, ('parse(x)', '线程')), (2, ('_eval(ans)', '完整范围'))]:
            hint = agent.respond.call_args_list[index].args[2]['repair_errors'][item['id']]
            for fragment in fragments:
                self.assertIn(fragment, hint)
        self.assertFalse(self.ledger.failures())
        self.assertIn(text, [row['text'] for row in self.board.open_questions])

    def test_e1_10_quote_complete_answer_not_question(self):
        item = self.question('错误提示需要区分哪些错误？', 'Q-018')
        answer = '区分除数为零、括号不匹配、语法或格式错误及不支持的运算，便于用户判断如何修改'
        full = self.question('哪些计算错误需要在提示中区分？', 'Q-089')
        short = self.question('首版错误提示需要分别识别哪些情况：输入格式错误、括号不匹配、除数为零或不支持的运算？', 'Q-090')
        self.board.resolve_question(full['id'], answer)
        self.board.resolve_question(short['id'], '分别识别上述四种情况')
        agent = Mock()
        agent.respond.side_effect = [dict(items=[dict(id=item['id'], action='resolved', basis_ids=[source['id']],
                                                     resolution=quote)]) for source, quote in
                                     [(short, short['text'] + short['resolution']), (full, answer)]]
        prepare_human_gate(self.board, agent, EventLog(), final=True, ledger=self.ledger)
        hint = agent.respond.call_args_list[1].args[2]['repair_errors'][item['id']]
        for fragment in ('？', '?', 'answered_questions[].answer', 'human'):
            self.assertIn(fragment, hint)
        self.assertEqual(item['resolution'], answer)
        self.assertEqual(item['resolution_basis_ids'], [full['id']])
        self.assertTrue(self.ledger.is_covered(item['id']))
        context = agent.respond.call_args.args[2]
        context['evidence_scope'][short['id']] = short['text'].replace('除数为零', '数值溢出')
        with self.assertRaisesRegex(ContractError, '不一致'):
            validate_review(dict(items=[dict(id=item['id'], action='resolved', basis_ids=[full['id']],
                                             resolution=answer)]), context)

    def test_e1_12_context_for_unmapped_followups(self):
        for subject, followup in [('历史记录是否保存', '最多保留几个'),
                                  ('错误提示区分哪些错误', '是否需要指出位置或提供修正示例')]:
            self.assertEqual(unmapped_clauses(subject + '？' + followup + '？', [subject]),
                             [f'关于「{subject}」：{followup}？'])

    def test_e1_12_merge_only_matching_cards(self):
        failure = self.question('计算失败后，最近一次成功结果是否继续保留供后续计算？', 'Q-078')
        same = self.question('一次' + failure['text'], 'Q-094')
        different = self.question('连续两次' + failure['text'])
        shorter = self.question('错误提示需要给出可用的输入格式示例吗？', 'Q-086')
        example = self.question('错误提示需要提供可用的输入格式示例或修正建议吗？', 'Q-080')
        required = self.question('错误提示需要提供可用的输入格式示例和修正建议吗？')
        merge_duplicates(self.board)
        self.assertEqual(same.get('duplicate_of'), failure['id'])
        self.assertEqual(shorter.get('duplicate_of'), example['id'])
        self.assertFalse(different.get('duplicate_of'))
        self.assertFalse(required.get('duplicate_of'))
        for target, alias, other in [(failure, same, different), (example, shorter, required)]:
            context = dict(items=[alias], pending_cards=[target])
            validate_review(dict(items=[dict(id=alias['id'], action='merge', target_id=target['id'])]), context)
            with self.assertRaises(ContractError):
                validate_review(dict(items=[dict(id=other['id'], action='merge', target_id=target['id'])]),
                                dict(items=[other], pending_cards=[target]))

    def test_e1_08_isolate_bad_and_empty_batches(self):
        rows = [self.question(f'第{index}组如何展示结果？') for index in range(12)]
        bad = rows[3]['id']

        def review(stage, role, context):
            items = context['items']
            if len(items) > 6:
                return {'items': []}
            if any(item['id'] == bad for item in items):
                raise ContractError('LLM_BAD_JSON', 'bad', 'content')
            return {'items': [dict(item, action='human', questions=[{'text': item['text']}])
                              for item in items]}

        prepare_human_gate(self.board, Mock(respond=review), EventLog(), ledger=self.ledger)
        self.assertEqual([bad], [entry['item_id'] for entry in self.ledger.failures()])
        self.assertEqual(len(_pending_items(self.board, {})), 11)

    def test_e1_05_require_exact_related_evidence(self):
        for heading, answer, question in [
                ('你希望工具支持哪些运算？', '仅加减乘除、括号和小数', '目标用户输入 2**3 或 sqrt(9) 等表达式时，首版是否需要支持？'),
                ('你希望工具支持哪些运算？', '仅加减乘除、括号和小数', '是否确认首版只支持四则运算、括号和小数？'),
                ('关闭工具后，最近计算结果还需要保留吗？', '不需要，只在本次使用期间保留', '最近结果是否只需在当前进程中保留？'),
                ('关闭工具后，最近计算结果还需要保留吗？', '不需要，只在本次使用期间保留', '本轮最关键的假设是：历史仅需在本次运行期间保留。')]:
            context = dict(items=[dict(id='Q-010', text=question)], evidence={'Q-003': answer},
                           evidence_scope={'Q-003': heading})
            row = dict(id='Q-010', action='resolved', basis_ids=['Q-003'], resolution=answer)
            validate_review(dict(items=[row]), context)
            with self.assertRaises(ContractError):
                validate_review(dict(items=[dict(row, resolution='必须' + answer)]), context)
            context['items'][0]['text'] = '你希望工具支持在线支付吗？'
            with self.assertRaises(ContractError):
                validate_review(dict(items=[row]), context)

    def test_e1_01_execution_advice(self):
        self.assertEqual(unmapped_clauses('输入方式如何选择？用目标用法验证输入与错误提示。', ['输入方式如何选择？']), [])

    def test_e1_05_conflicting_human_decision_requires_repair(self):
        for answer in ('允许导出订单', '禁止导出订单'):
            row = self.board.add_question('订单是否允许导出？', source='clarify')
            self.board.resolve_question(row['id'], answer)
        item = self.question('订单是否允许导出为表格？')
        agent = Mock()
        agent.respond.return_value = dict(items=[dict(id=item['id'], action='resolved',
                                                      resolution='允许导出订单', basis_ids=['Q-001'])])
        prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
        self.assertIn('human', agent.respond.call_args.args[2]['repair_errors'][item['id']])
        self.assertFalse(item['resolution'])

    def test_e1_07_older_checkpoint_reserves_answered_child_ids(self):
        first = self.question('是否允许删除订单？')
        second = self.question('是否允许导出订单？')
        snapshot = self.board.snapshot()
        agent = Mock()
        agent.respond.return_value = dict(items=[dict(id=first['id'], action='human',
                                                      questions=[dict(text=first['text'])])])
        prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
        answered = first['gate_children'][0]
        apply_gate_answers(self.board, {answered: '禁止删除'})
        gate_cover_from_answers(self.board, self.ledger)
        restored = Blackboard.from_snapshot(snapshot)
        agent.respond.return_value = dict(items=[dict(id=second['id'], action='human',
                                                      questions=[dict(text=second['text'])])])
        prepare_human_gate(restored, agent, EventLog(), ledger=GateLedger.load(self.ledger.path))
        self.assertNotEqual(_pending_items(restored, {})[0]['id'], answered)
        self.assertEqual(agent.respond.call_args.args[2]['evidence'][answered], '禁止删除')

    def test_e1_02_options_cover_enumeration(self):
        row = self.question('建议：错误提示需要指出语法位置、原因或示例中的哪些内容？')
        agent = Mock()
        agent.respond.return_value = dict(items=[dict(id=row['id'], action='human', questions=[
            dict(text='要给出什么信息？', options=['出错位置', '错误原因', '正确示例'])])])
        prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
        self.assertEqual(len(row['gate_children']), 1)

    def test_e1_03_preserve_subject(self):
        gaps = unmapped_clauses('是否要求跨会话保留结果？谁负责定义这一预期，是否有重启后的验收证据？',
                                ['是否要求跨会话保留结果？', '是否有重启后的验收证据？'])
        self.assertEqual(len(gaps), 1)
        self.assertIn('跨会话', gaps[0])
        self.assertIn('谁负责', gaps[0])
        self.assertNotIn('验收证据', gaps[0])

    def test_e1_04_merge_input_modes_and_repair_unrelated_merge(self):
        card = self.question('首版支持命令行参数输入、交互式连续输入，还是两者？')
        card.update(human_ready=True, options=[])
        same = self.question('你希望首版每次计算一条表达式，还是启动后可以连续输入多条？')
        other = self.question('是否允许导出历史记录？')
        agent = Mock()
        agent.respond.side_effect = [dict(items=[dict(id=row['id'], action='merge', target_id=card['id'])
                                                 for row in (same, other)]),
                                     dict(items=[dict(id=other['id'], action='human', questions=[
                                         dict(text=other['text'], options=['允许导出', '禁止导出'])])])]
        prepare_human_gate(self.board, agent, EventLog(), ledger=self.ledger)
        self.assertEqual(same.get('duplicate_of'), card['id'])
        self.assertEqual(len(_pending_items(self.board, {})[-1]['options']), 2)
