"""Deterministic change previews for existing project tasks."""
import ast
from hashlib import sha256
import json
from pathlib import Path

from execution_contract import digest, workspace_files
from file_scope import overlaps


def classify(signals):
    if not isinstance(signals, dict):
        raise ValueError('变更特征必须是对象')
    modules = max(0, int(signals.get('modules_touched', 1)))
    broad = any(signals.get(key) for key in ('schema', 'public_api', 'permissions', 'billing'))
    new = signals.get('origin', 'existing') == 'new'
    tier = ('T3' if broad or modules >= 4 else 'T2') if new else (
        'T2' if broad or modules >= 4 else 'T0' if signals.get('local_fix') and modules <= 1 else 'T1')
    reasons = []
    if new:
        reasons.append('new_project')
    for key in ('schema', 'public_api', 'permissions', 'billing'):
        if signals.get(key):
            reasons.append(f'{key}_changed')
    if modules >= 4:
        reasons.append('multi_module_impact')
    if not reasons:
        reasons.append('local_reversible_fix' if tier == 'T0' else 'existing_project_increment')
    approvals = ['change_confirmation'] if tier == 'T0' else (
        ['spec_review', 'plan_approval', 'baseline_approval'] if broad or signals.get('new_acceptance')
        else ['change_confirmation'])
    return {'tier': tier, 'reason': '新工程' if new else '跨模块或公共契约变化' if broad or modules >= 4
            else '局部可逆修改' if tier == 'T0' else '已有工程增量修改',
            'reasons': reasons, 'required_approvals': approvals,
            'stages': ['confirm', 'execute', 'verify'] if tier == 'T0' else
                      ['requirements', 'design', 'confirm', 'execute', 'verify']}


def compute_draft_hash(draft: dict) -> str:
    """对真正被审批的草案核心内容计算稳定 SHA-256，防止客户端篡改范围。"""
    canonical = {
        'mode': draft.get('mode'),
        'summary': draft.get('summary'),
        'impact': draft.get('impact'),
        'allowed_write_paths': sorted(draft.get('allowed_write_paths') or []),
        'protected_paths': sorted(draft.get('protected_paths') or []),
        'repair_instructions': draft.get('repair_instructions') or [],
        'required_approvals': draft.get('required_approvals') or [],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return 'sha256:' + sha256(raw).hexdigest()


def inspect_project(root):
    root = Path(root).resolve()
    files = workspace_files(root)
    interfaces = {}
    for relative in files:
        if relative.endswith('.py'):
            try:
                tree = ast.parse((root / relative).read_text(encoding='utf-8-sig'))
                interfaces[relative] = [ast.unparse(n).split('\n', 1)[0][:500]
                    for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
            except (OSError, SyntaxError):
                interfaces[relative] = []
    return {'baseline_hash': digest(files), 'files': files, 'interfaces': interfaces,
            'git': (root / '.git').exists(), 'entry': 'main.py' if 'main.py' in files else None}


def impact(tasks, *, task_ids=(), requirements=(), files=()):
    tasks = list(tasks)
    ids = {t['task_id'] for t in tasks}
    unknown = set(task_ids) - ids
    if unknown:
        raise ValueError('UNKNOWN_TASK: ' + ', '.join(sorted(unknown)))
    affected, reasons = set(task_ids), {tid: '用户选定的修改目标' for tid in task_ids}
    for task in tasks:
        tid = task['task_id']
        if set(requirements).intersection(task.get('requirement_refs', [])):
            affected.add(tid); reasons[tid] = '需求引用变化'
        if files and task.get('write_paths') and overlaps(task.get('write_paths', []), files):
            affected.add(tid); reasons[tid] = '文件或接口范围变化'
    if not affected and (requirements or files):
        affected = set(ids)
        reasons = {tid: '缺少精确映射，保守扩大复验范围' for tid in ids}
    changed = True
    while changed:
        changed = False
        for task in tasks:
            if task['task_id'] not in affected and affected.intersection(task.get('depends_on', [])):
                affected.add(task['task_id']); reasons[task['task_id']] = '依赖检查失效'; changed = True
    return {'impacted_task_ids': sorted(affected), 'retained_task_ids': sorted(ids - affected),
            'reasons': reasons, 'new_tasks': [], 'new_edges': []}
