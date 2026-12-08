"""人工入口前整理讨论条目，证据不足时保留原文供后续处理。"""
from __future__ import annotations

import re
from copy import deepcopy
from .contracts import new_id, ContractError
from .roles import role_card


TECHNICAL = re.compile(r"(?<![A-Za-z0-9_])(?:argv|stdin|stdout|stderr|shell|CI|argparse|Decimal|API|SDK)(?![A-Za-z0-9_])|"
                       r"操作数|运算符|一元|数据结构|退出码|命令行|表达式|数据库|线程|协议|`|\w+\.py\b", re.I)
USER_FACT = re.compile(r"谁|负责人|验收人|预算|期限|截止|联系方式|目标用户|使用者|客户|使用场景")


def plain_question(text):
    return (isinstance(text, str) and 2 <= len(text.strip()) <= 120
            and not TECHNICAL.search(text) and len(re.findall(r"[？?]", text)) <= 1
            and not re.search(r"[；;]|，.*(?:主要使用场景|另外|同时还)|[，,].*(?:谁|是否|还是)", text))


def _validate_review(data, context):
    known = {row['id'] for row in context['items']}
    evidence = set(context['evidence'])
    rows = data.get('items')
    if not isinstance(rows, list) or {r.get('id') for r in rows if isinstance(r, dict)} != known or len(rows) != len(known):
        raise ValueError('讨论整理必须逐项返回原编号')
    for row in rows:
        action = row.get('action')
        if action == 'resolved':
            if (not isinstance(row.get('resolution'), str) or not row['resolution'].strip()
                    or not isinstance(row.get('basis_ids'), list) or not row['basis_ids']
                    or not set(row['basis_ids']) <= evidence
                    or re.fullmatch(r'.*(?:按最小范围继续|采用最小实现|按假设继续)[。！! ]*', row['resolution'])):
                raise ValueError('内部裁决必须引用给定依据，不能用最小范围充当答案')
        elif action == 'human':
            questions = row.get('questions')
            if not isinstance(questions, list) or not 1 <= len(questions) <= 4:
                raise ValueError('人工问题需按单一业务决定拆分')
            for question in questions:
                options = question.get('options', [])
                if not plain_question(question.get('text')) or not isinstance(options, list):
                    raise ValueError('人工题干必须是普通人可理解的单一问题')
                if options and (not 2 <= len(options) <= 6 or len(set(options)) != len(options)):
                    raise ValueError('选项必须独立且不重复；信息填写题使用空选项')
                if any(not plain_question(o) or re.search(r'最小范围|完整范围|待定|终端用户|非技术用户', o) for o in options):
                    raise ValueError('选项不得包含技术术语或空泛的范围模板')
        elif action != 'discuss':
            raise ValueError('未知整理动作')
    return data


def validate_review(data, context):
    try:
        return _validate_review(data, context)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise ContractError('INVALID_HUMAN_REVIEW', str(error), 'items') from error


def prepare_human_gate(board, agent, events):
    items = []
    for row in board.open_questions + board.unresolved_blocking():
        if row.get('resolution') or row.get('gate_children') or row.get('human_ready'):
            continue
        # 简单的用户事实可直接填写，无需为填写题编造选项。
        if (row['id'].startswith('Q-') and USER_FACT.search(row['text'])
                and plain_question(row['text']) and not re.search(r'还是|或者|或是|是否', row['text'])):
            row['triage'] = 'needs_human'
            row['human_ready'] = True
            row['options'] = []
            continue
        row['triage'] = 'needs_discussion'
        items.append({'id': row['id'], 'text': row['text'], 'consequence': row.get('consequence', '')})
    if not items:
        return
    evidence = {'IDEA': board.idea}
    evidence.update({f'C-{i}': str(c) for i, c in enumerate(board.constraints)})
    evidence.update({r['id']: r['text'] for r in board.claims})
    evidence.update({r['id']: r['resolution'] for r in board.open_questions if r.get('owner') == 'human' and r.get('resolution')})
    context = {'items': items, 'evidence': evidence, 'decisions': board.decisions,
               'options': board.options, 'stage': board.stage}
    try:
        raw = validate_review(agent.respond('human_review', role_card('tech'), deepcopy(context)), context)
    except Exception as error:
        events.emit('system', 'human_review_failed', f'人工入口整理失败，保留原始问题：{type(error).__name__}')
        return
    by_id = {r['id']: r for r in board.open_questions + board.objections}
    for result in raw['items']:
        row = by_id[result['id']]
        action = result['action']
        if action == 'resolved':
            # 首轮只有问题，没有完整方案；留待正式讨论后再裁决。
            if board.stage == 'clarify':
                continue
            row['resolution'] = result['resolution']
            row['resolution_basis_ids'] = list(result['basis_ids'])
            row['owner'] = 'system:discussion'
            if row['id'].startswith('OBJ-'):
                row.update(status='resolved', outcome='discussion', decided_by='system:discussion')
            board.add_decision(scope=f"讨论裁决 {row['id']}", choice=result['resolution'],
                               reason='依据：' + ', '.join(result['basis_ids']), decider='system:discussion')
        elif action == 'human':
            row['gate_children'] = []
            row['triage'] = 'delegated'
            for question in result['questions']:
                child = {'id': new_id('Q', board.open_questions), 'text': question['text'],
                         'source': 'discussion', 'blocking': bool(row.get('blocking') or row.get('severity') == 'blocking'),
                         'owner': 'human', 'resolution': None, 'human_ready': True,
                         'parent_id': row['id'], 'original': row['text'],
                         'options': [{'key': chr(65+i), 'text': t} for i, t in enumerate(question.get('options', []))]}
                board.open_questions.append(child)
                row['gate_children'].append(child['id'])
        events.emit('architect', 'human_reviewed', f"{row['id']}：{action}", object_type='question', object_id=row['id'], version=board.version)


def apply_gate_answers(board, answers):
    for row in board.open_questions:
        if ((row.get('human_ready') or row.get('blocking'))
                and answers.get(row['id']) and not row.get('resolution')):
            board.resolve_question(row['id'], answers[row['id']], owner='human')
            board.add_decision(scope=f"澄清 {row['id']}", choice=answers[row['id']], reason='人工答复', decider='human')
    by_id = {r['id']: r for r in board.open_questions}
    for parent in board.open_questions + board.objections:
        children = [by_id.get(i) for i in parent.get('gate_children', [])]
        if (not children or parent.get('resolution')
                or not all(c and c.get('resolution') and c.get('owner') == 'human' for c in children)):
            continue
        resolution = '；'.join(f"{c['text']} {c['resolution']}" for c in children)
        if parent['id'].startswith('OBJ-'):
            board.resolve_objection(parent['id'], resolution)
        else:
            board.resolve_question(parent['id'], resolution, owner='human')
        board.add_decision(scope=f"人工裁决 {parent['id']}", choice=resolution,
                           reason='拆分问题逐项答复：' + ', '.join(parent['gate_children']), decider='human')
