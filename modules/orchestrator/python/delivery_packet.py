"""Rebuildable Markdown views of the existing structured delivery records."""
import json


def documents(spec, plan, tasks, delivery, gate, report=None):
    spec, plan = spec or {}, plan or {}
    def block(value):
        return '```json\n' + json.dumps(value, ensure_ascii=False, indent=2) + '\n```\n'
    identity = {k: spec.get(k) for k in ('spec_id', 'version', 'hash', 'status')}
    refs = '\n'.join('- ' + str(row.get('id')) + ': ' + str(row.get('text', row.get('description', '')))
                     for row in spec.get('acceptance', []))
    records = [{k: task.get(k) for k in ('task_id', 'name', 'status', 'execution',
                'requirement_refs', 'design_refs', 'write_paths', 'evidence_current')}
               for task in tasks]
    evidence = {'can_confirm': gate['can_confirm'], 'technical_verified': gate['technical_verified'],
                'reasons': gate['reasons'], 'report': 'acceptance_report.json' if report else None}
    return {
        'proposal.md': '# 变更与交付说明\n\n状态以结构化规格为准。\n\n' + block(identity),
        'prd.md': '# 已确认产品需求\n\n' + block(identity) + '\n' + refs,
        'spec.md': '# 工程规格\n\n' + block(spec),
        'tasks.md': '# 任务与执行尝试\n\n' + block({'plan_id': plan.get('plan_id'), 'tasks': records}),
        'test.md': '# 独立验收映射\n\n来源：当前规格 acceptance；测试政策和基线不得自行降低。\n\n' + refs,
        'evidence.md': '# 当前交付证据\n\n' + block(evidence),
    }
