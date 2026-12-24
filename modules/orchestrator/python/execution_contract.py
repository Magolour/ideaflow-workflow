"""Version pins and atomic records for the existing workbench runtime."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from delivery_files import excluded
from file_scope import resolve_inside

CONTROL = {'saves', 'archive', 'requirements', 'attempts', 'changes', 'change-packets',
           'reviews', 'summary.json', 'task_flow.png', 'uploaded.json', 'execution-state.json',
           '.llm_config.json', 'json'}


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        from win_process import replace_with_retry
        replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def workspace_files(root):
    root = Path(root).resolve()
    files = {}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(root)
        kept_dirs = []
        for d in sorted(dirnames):
            child_rel = rel_dir / d if rel_dir.parts else Path(d)
            if excluded(child_rel) or child_rel.parts[0] in CONTROL or d.endswith('.tmp'):
                continue
            child_path = cur_dir / d
            if child_path.is_symlink():
                raise ValueError('LINKED_PRODUCT_PATH: ' + child_rel.as_posix())
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.endswith('.tmp') or name == '.env' or name.startswith('.env.'):
                continue
            relative = rel_dir / name if rel_dir.parts else Path(name)
            if excluded(relative) or relative.parts[0] in CONTROL:
                continue
            path = cur_dir / name
            if path.is_symlink():
                raise ValueError('LINKED_PRODUCT_PATH: ' + relative.as_posix())
            if not path.is_file():
                continue
            resolve_inside(root, relative.as_posix())
            files[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(files.items()))


def execution_input_pin(spec, plan, scaffold, authorization=None, *, pin_version=2):
    if pin_version == 1:
        if authorization is not None or (plan or {}).get("feature_auth_hash"):
            raise ValueError("INPUT_VERSION_STALE: feature pin downgrade")
        return dict(pin_version=1, **inputs(spec, plan, scaffold))
    if pin_version != 2:
        raise ValueError("Unsupported pin version")
    import change_control
    import scaffold_contract as schema

    schema.require_valid(plan, "plan.schema.json", "published plan")
    expected = change_control.feature_authorization(spec, scaffold, plan)
    if (authorization is not None and expected != authorization) or any(
            plan.get(key) != expected[key] for key in ("feature_auth_hash", "scaffold_hash", "plan_core_hash")):
        raise ValueError("INPUT_VERSION_STALE: authorization mismatch")
    return dict(pin_version=2, spec=digest(spec), scaffold=digest(scaffold),
                plan=digest(plan), **expected)


def verify_execution_input_pin(pin, spec, plan, scaffold, authorization=None):
    current = (execution_input_pin(spec, plan, scaffold, authorization, pin_version=pin["pin_version"])
               if "pin_version" in pin else inputs(spec, plan, scaffold))
    if current != pin:
        raise ValueError("INPUT_VERSION_STALE: execution inputs changed")


def inputs(spec, plan, scaffold=None):
    if any(key in (plan or {}) for key in ("feature_auth_hash", "feature_id", "plan_core_hash")):
        return execution_input_pin(spec, plan, scaffold)
    tasks = [{k: t.get(k) for k in ('task_id', 'kind', 'name', 'deliverable',
             'depends_on', 'write_paths', 'acceptance_items', 'design_refs', 'requirement_refs')}
             for t in (plan or {}).get('tasks', [])]
    return {'spec': digest(spec), 'plan': digest(tasks),
            'scaffold': digest(scaffold)}


def command_kind(command, task):
    text = str(command).lower()
    if text == 'manual' or text.startswith(('codegen:', 'repair')):
        return 'generation' if text.startswith('codegen:') else 'manual'
    if 'py_compile' in text or 'compileall' in text:
        return 'syntax'
    if task.get('kind') == 'test' and any(s in text for s in
            ('unittest', 'pytest', 'node --test', 'vitest', 'jest', 'playwright')):
        return 'test'
    return 'command'


def gate_status(root, checks, pin, *, required=True, strict_report=False):
    reasons = []
    if not required:
        return {'can_confirm': True, 'technical_verified': False,
                'reasons': ['历史任务或离线演示仅确认记录，不代表技术验收通过。']}
    gate = (checks or {}).get('t_acc') or {}
    if gate.get('status') != 'passed' or gate.get('exit_code') != 0:
        reasons.append('T-ACC 尚未通过')
    report = Path(gate.get('report_path') or '__missing_report__')
    if not pin or not report.is_file():
        reasons.append('缺少当前版本的验收证据')
    else:
        try:
            raw = report.read_bytes()
            body = json.loads(raw)
            from acceptance_report import validate_acceptance_report
            # Pre-v2 signoff stored only a status and a pair of digests.
            legacy = (body == {'status': 'passed'}
                      and set(pin) == {'workspace_hash', 'report_hash'}
                      and set(gate) == {'status', 'exit_code', 'report_path'}
                      and type(gate['exit_code']) is int)
            if strict_report or not legacy:
                validate_acceptance_report(body, policy_version=pin.get("policy_version"),
                                           capability=pin.get("capability"), report_path=report)
            if body.get('status') != 'passed':
                reasons.append('验收报告正文未通过')
            if hashlib.sha256(raw).hexdigest() != pin.get('report_hash'):
                reasons.append('验收报告已变化')
            if digest(workspace_files(root)) != pin.get('workspace_hash'):
                reasons.append('被测工程已变化，需要重新验收')
            for filename, expected in pin.get('verification_inputs', {}).items():
                source = Path(filename)
                if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != expected:
                    reasons.append('验收政策或冻结基线已变化，需要重新验收')
                    break
        except (OSError, ValueError, AttributeError) as exc:
            reasons.append(str(exc))
    return {'can_confirm': not reasons, 'technical_verified': not reasons,
            'reasons': reasons, 'evidence_ref': gate.get('report_path'),
            'evidence_hash': (pin or {}).get('report_hash')}
