"""Deterministic change previews for existing project tasks."""
import ast
from hashlib import sha256
import json
import posixpath
import re
from pathlib import Path

from execution_contract import digest, workspace_files
from file_scope import overlaps


def stable_task_identity(task: dict) -> tuple[str, str, str]:
    module = (task.get('design_refs') or [task.get('module_id') or ''])[0]
    paths = sorted(posixpath.normpath(path.replace('\\', '/')) for path in task.get('write_paths') or [])
    if paths == [str(task.get('task_id')).lower() + '.py']:
        paths = []
    name = task.get('segment_identity') or task.get('name') or task.get('deliverable') or ''
    segment = re.sub(r'\bT\d+[TR]?\b', '', name, flags=re.I)
    return str(module), task.get('kind') or 'code', '|'.join(paths) or ' '.join(segment.split()).casefold()


def diff_task_graphs(old_tasks, old_edges, new_tasks, new_edges, *, changed_modules=(), changed_acceptance=()):
    def graph(tasks, edges):
        by_key, by_id = {}, {}
        for task in tasks.values() if isinstance(tasks, dict) else tasks:
            key = stable_task_identity(task)
            if key in by_key or task['task_id'] in by_id:
                raise ValueError(f'任务身份不唯一：{key}')
            by_key[key] = task
            by_id[task['task_id']] = key
        links = {(by_id[edge['from']], by_id[edge['to']]) for edge in edges}
        links.update((by_id[parent], key) for key, task in by_key.items()
                     for parent in task.get('depends_on') or [])
        return by_key, links

    old, prior = graph(old_tasks, old_edges)
    new, current = graph(new_tasks, new_edges)
    shared = old.keys() & new.keys()
    affected = old.keys() ^ new.keys()
    affected.update(child for parent, child in prior ^ current)
    for key in shared:
        for task in (old[key], new[key]):
            refs = set(task.get('acceptance_ids') or [])
            refs.update(re.findall(r'\bACC-[\w-]+', str(task.get('acceptance_items') or [])))
            if (key[0] in changed_modules or refs.intersection(changed_acceptance)
                    or set(task.get('design_refs') or []).intersection(changed_modules)):
                affected.add(key)
    children = {}
    for parent, child in prior | current:
        children.setdefault(parent, set()).add(child)
    pending = list(affected)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in affected:
                pending.append(child)
                affected.add(child)

    def ids(table, keys):
        return sorted(table[key]['task_id'] for key in keys)

    def links(table, pairs):
        return [{'from': table[parent]['task_id'], 'to': table[child]['task_id']}
                for parent, child in sorted(pairs)]

    return dict(retained=ids(new, shared - affected), reopened=ids(new, shared & affected),
                added=ids(new, new.keys() - shared), removed=ids(old, old.keys() - shared),
                renumbered={old[key]['task_id']: new[key]['task_id'] for key in sorted(shared)
                            if old[key]['task_id'] != new[key]['task_id']},
                invalidated_evidence=ids(old, affected & old.keys()),
                added_edges=links(new, current - prior), removed_edges=links(old, prior - current))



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
    if draft.get("mode") == "feature":
        canonical.update(proposed_spec=draft.get("proposed_spec"), spec_diff=draft.get("spec_diff"),
                         base_revision=draft.get("base_revision"))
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


def plan_core(plan):
    # Publication metadata and derived digests cannot participate in authorization.
    return {key: value for key, value in plan.items() if key not in {
        "status", "created_at", "approved_by", "approved_at", "hash",
        "feature_auth_hash", "plan_core_hash", "scaffold_hash"}}


def feature_authorization(spec, scaffold, plan):
    import scaffold_contract as schema
    import spec_gate

    schema.require_valid(spec, "spec.schema.json", "spec")
    spec_gate.validate_spec_review(spec)
    if spec.get("parent_snapshot_ref"):
        checks = spec["review"]["audit"]["checks"]
        if (spec["review"].get("reviewer_role") != "independent_spec_reviewer" or
                any(checks.get(key) is not True for key in (
                    "production_eligible", "existing_acceptance_preserved",
                    "snapshot_chain_continuous", "independent_reviewer"))):
            raise ValueError("SPEC_APPROVAL_REQUIRED")
    schema.require_valid(scaffold, "scaffold-contract.schema.json", "scaffold")
    if (scaffold["spec_id"] != spec["spec_id"] or plan.get("spec_ref") != spec_gate._spec_ref(spec)
            or scaffold["contract_hash"] != schema._scaffold_contract_hash(scaffold)):
        raise ValueError("INPUT_VERSION_STALE: invalid specification or scaffold reference")
    if any(task.get("feature_id", plan["feature_id"]) != plan["feature_id"] for task in plan["tasks"]):
        raise ValueError("INPUT_VERSION_STALE: task feature mismatch")
    payload = {k: v for k, v in scaffold.items() if k not in {"contract_hash", "created_at"}}
    auth = dict(feature_id=plan["feature_id"], spec_body_hash=spec_gate.spec_body_hash(spec),
                scaffold_hash=digest(payload), plan_core_hash=digest(plan_core(plan)))
    auth["feature_auth_hash"] = digest(auth)
    schema.require_valid(auth, "feature-authorization.schema.json", "authorization")
    return auth


def publish_feature_plan(spec, scaffold, plan, *, feature_id, status, created_at):
    from copy import deepcopy
    import scaffold_contract as schema

    published = deepcopy(plan_core(plan))
    published.update(feature_id=feature_id, status=status, created_at=created_at)
    published.setdefault("execution_strategy", "feature")
    auth = feature_authorization(spec, scaffold, published)
    for key in ("scaffold_hash", "plan_core_hash", "feature_auth_hash"):
        published[key] = auth[key]
    schema.require_valid(published, "plan.schema.json", "published plan")
    return published, auth


def compile_feature_plan(spec, plan, feature_id, retained=()):
    from copy import deepcopy
    import scaffold_contract

    scaffold = scaffold_contract.build_scaffold_contract(spec)
    plan = deepcopy(plan)
    for task in plan["tasks"]:
        # Sub-half-day legacy estimates remain in the spec, outside the plan schema range.
        if task.get("estimate_days", 1) < 0.5:
            task.pop("estimate_days")
        if not plan.get("feature_id") or task.get("feature_id"):
            task["feature_id"] = feature_id
        task["historical_retained"] = task["task_id"] in retained and task.get("kind") == "code"
        task.setdefault("owned_paths", list(task.get("write_paths", [])))
        task.setdefault("scope_kind", "file")
    return publish_feature_plan(spec, scaffold, plan, feature_id=feature_id,
                                status=plan["status"], created_at=plan["created_at"])
